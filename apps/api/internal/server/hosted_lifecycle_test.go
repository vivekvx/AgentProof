package server

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/go-jose/go-jose/v4"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/vivekvx/AgentProof/db"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	enums "go.temporal.io/api/enums/v1"
	"go.temporal.io/sdk/client"
)

// This opt-in test uses real PostgreSQL, Temporal and a separate Python worker.
// Its database must be a fresh isolated synthetic database; it never cleans up rows.
func TestHostedTwoDeveloperLifecycle(t *testing.T) {
	adminURL := os.Getenv("R2A_TEST_ADMIN_URL")
	if adminURL == "" {
		t.Skip("set R2A_TEST_ADMIN_URL for isolated lifecycle test")
	}
	traceExporter := tracetest.NewInMemoryExporter()
	providerTrace := sdktrace.NewTracerProvider(sdktrace.WithSyncer(traceExporter))
	oldProvider := otel.GetTracerProvider()
	otel.SetTracerProvider(providerTrace)
	otel.SetTextMapPropagator(propagation.TraceContext{})
	defer func() { otel.SetTracerProvider(oldProvider); _ = providerTrace.Shutdown(context.Background()) }()
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Second)
	defer cancel()
	admin, err := pgxpool.New(ctx, adminURL)
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close()
	if err = db.Migrate(ctx, admin); err != nil {
		t.Fatal(err)
	}
	config, err := pgxpool.ParseConfig(adminURL)
	if err != nil {
		t.Fatal(err)
	}
	config.ConnConfig.User = "agentproof_runtime"
	config.ConnConfig.Password = "agentproof_runtime_local_only"
	config.MaxConns = 1
	pool, err := pgxpool.NewWithConfig(ctx, config)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	var super, bypass, owner bool
	err = pool.QueryRow(ctx, `SELECT r.rolsuper,r.rolbypassrls,c.relowner=r.oid FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname=current_user AND c.oid='benchmark_evaluation_projects'::regclass`).Scan(&super, &bypass, &owner)
	if err != nil || super || bypass || owner {
		t.Fatalf("unsafe runtime role: %v %v %v %v", super, bypass, owner, err)
	}
	t.Log("runtime: non-superuser, NOBYPASSRLS, non-owner; legacy execution tables rely on API scoping")

	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	var issuer string
	var browserNonce, browserChallenge, browserSubject string
	browserSubject = "developer-a"
	var browserSign func(string, string, map[string]any) string
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/keys" {
			_ = json.NewEncoder(w).Encode(jose.JSONWebKeySet{Keys: []jose.JSONWebKey{{Key: &key.PublicKey, KeyID: "synthetic", Algorithm: "RS256", Use: "sig"}}})
			return
		}
		if r.URL.Path == "/authorize" {
			browserNonce = r.URL.Query().Get("nonce")
			browserChallenge = r.URL.Query().Get("code_challenge")
			if r.URL.Query().Get("code_challenge_method") != "S256" || r.URL.Query().Get("audience") != "agentproof-api" {
				t.Error("browser authorization lacks PKCE or audience")
			}
			callback, e := url.Parse(r.URL.Query().Get("redirect_uri"))
			if e != nil {
				t.Error(e)
				return
			}
			query := callback.Query()
			query.Set("code", "browser-code")
			query.Set("state", r.URL.Query().Get("state"))
			callback.RawQuery = query.Encode()
			http.Redirect(w, r, callback.String(), 302)
			return
		}
		if r.URL.Path == "/token" {
			_ = r.ParseForm()
			proof := sha256.Sum256([]byte(r.Form.Get("code_verifier")))
			if r.Form.Get("code") != "browser-code" || base64.RawURLEncoding.EncodeToString(proof[:]) != browserChallenge {
				t.Error("invalid browser code exchange")
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"access_token": browserSign("at+jwt", "agentproof-api", map[string]any{"scope": "agentproof:api"}), "id_token": browserSign("JWT", "browser-client", map[string]any{"nonce": browserNonce}), "token_type": "Bearer", "expires_in": 3600})
			return
		}
		if r.URL.Path == "/identity/b" {
			browserSubject = "developer-b"
			w.WriteHeader(204)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"issuer": issuer, "jwks_uri": issuer + "/keys", "authorization_endpoint": issuer + "/authorize", "token_endpoint": issuer + "/token", "id_token_signing_alg_values_supported": []string{"RS256"}})
	}))
	defer provider.Close()
	issuer = provider.URL
	verifier, err := NewOIDCVerifier(ctx, issuer, "agentproof-api")
	if err != nil {
		t.Fatal(err)
	}
	sign := func(subject, typ, aud, scope string, expiry time.Time) string {
		signer, e := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: key}, (&jose.SignerOptions{}).WithType(jose.ContentType(typ)).WithHeader("kid", "synthetic"))
		if e != nil {
			t.Fatal(e)
		}
		body, _ := json.Marshal(map[string]any{"iss": issuer, "sub": subject, "aud": aud, "scope": scope, "exp": expiry.Unix(), "iat": time.Now().Unix()})
		signed, e := signer.Sign(body)
		if e != nil {
			t.Fatal(e)
		}
		raw, e := signed.CompactSerialize()
		if e != nil {
			t.Fatal(e)
		}
		return raw
	}
	browserSign = func(typ, aud string, extra map[string]any) string {
		claims := map[string]any{"iss": issuer, "sub": browserSubject, "aud": aud, "exp": time.Now().Add(time.Hour).Unix(), "iat": time.Now().Unix()}
		for k, v := range extra {
			claims[k] = v
		}
		body, _ := json.Marshal(claims)
		signer, e := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: key}, (&jose.SignerOptions{}).WithType(jose.ContentType(typ)).WithHeader("kid", "synthetic"))
		if e != nil {
			t.Fatal(e)
		}
		signed, e := signer.Sign(body)
		if e != nil {
			t.Fatal(e)
		}
		raw, e := signed.CompactSerialize()
		if e != nil {
			t.Fatal(e)
		}
		return raw
	}
	tokens := []string{sign("developer-a", "at+jwt", "agentproof-api", "agentproof:api", time.Now().Add(time.Hour)), sign("developer-b", "at+jwt", "agentproof-api", "agentproof:api", time.Now().Add(time.Hour))}
	address := os.Getenv("R2A_TEST_TEMPORAL_ADDRESS")
	if address == "" {
		t.Fatal("R2A_TEST_TEMPORAL_ADDRESS required")
	}
	temporal, err := client.Dial(client.Options{HostPort: address})
	if err != nil {
		t.Fatal(err)
	}
	defer temporal.Close()
	queue := "r2a-" + uuid.NewString()
	t.Setenv("AGENTPROOF_TASK_QUEUE", queue)
	root, err := filepath.Abs("../../../..")
	if err != nil {
		t.Fatal(err)
	}
	workerLog, err := os.CreateTemp("", "agentproof-r2a-worker-*.log")
	profiles := t.TempDir()
	profile, readErr := os.ReadFile(filepath.Join(root, "examples/external-agent.v1.json"))
	if readErr != nil {
		t.Fatal(readErr)
	}
	if writeErr := os.WriteFile(filepath.Join(profiles, "my-http-agent.v1.json"), profile, 0600); writeErr != nil {
		t.Fatal(writeErr)
	}
	t.Setenv("AGENTPROOF_MODEL_CONFIG_DIR", profiles)
	if err != nil {
		t.Fatal(err)
	}
	defer workerLog.Close()
	t.Log("worker log:", workerLog.Name())
	startWorker := func() *exec.Cmd {
		cmd := exec.CommandContext(ctx, "uv", "run", "--project", "engine", "--frozen", "python", "-m", "agentproof.worker")
		cmd.Dir = root
		runtimeURL := config.ConnConfig.ConnString()
		cmd.Env = append(os.Environ(), "DATABASE_URL="+runtimeURL, "TEMPORAL_ADDRESS="+address, "AGENTPROOF_TASK_QUEUE="+queue, "AGENTPROOF_AUTH_MODE=oidc", "OTEL_EXPORTER_OTLP_ENDPOINT=")
		cmd.Stdout = workerLog
		cmd.Stderr = workerLog
		if e := cmd.Start(); e != nil {
			t.Fatal(e)
		}
		return cmd
	}
	worker := startWorker()
	defer func() { _ = worker.Process.Signal(os.Interrupt); _ = worker.Wait() }()
	api := &Server{Pool: pool, Starter: TemporalStarter{Client: temporal}, HostedAuth: verifier, BearerToken: strings.Repeat("synthetic", 8), HostedSessionSigningKey: strings.Repeat("hosted-signing-only-", 3), BrowserAuth: &BrowserAuth{OIDC: verifier, ClientID: "browser-client", ClientSecret: "synthetic-client", APIAudience: "agentproof-api"}}
	webPort := 0
	if os.Getenv("R2A_BROWSER_TEST") == "1" {
		listener, e := net.Listen("tcp", "127.0.0.1:0")
		if e != nil {
			t.Fatal(e)
		}
		webPort = listener.Addr().(*net.TCPAddr).Port
		_ = listener.Close()
		api.BrowserAuth.Origin = fmt.Sprintf("http://127.0.0.1:%d", webPort)
	}
	httpServer := httptest.NewServer(api.Routes())
	defer func() { httpServer.Close() }()
	dispatchCtx, stopDispatch := context.WithCancel(ctx)
	defer stopDispatch()
	go api.DispatchBenchmarks(dispatchCtx)
	projectSecrets := map[string]string{}
	credentialIDs := map[string]string{}
	sessionProjects := map[string]string{}
	request := func(token, project, method, path, body string, want int) map[string]any {
		req, e := http.NewRequestWithContext(ctx, method, httpServer.URL+path, strings.NewReader(body))
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		if secret := projectSecrets[project]; secret != "" {
			req.Header.Set("X-AgentProof-Project-Credential", secret)
		} else if secret := projectSecrets[sessionProjects[token]]; secret != "" {
			req.Header.Set("X-AgentProof-Project-Credential", secret)
		}
		if project != "" {
			req.Header.Set("X-AgentProof-Project", project)
		}
		response, e := http.DefaultClient.Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer response.Body.Close()
		data, _ := io.ReadAll(response.Body)
		if want == 201 && response.StatusCode == 409 && strings.Contains(path, "/external/sessions/") {
			return nil
		}
		if response.StatusCode != want {
			t.Fatalf("%s %s: %d want %d: %s", method, path, response.StatusCode, want, data)
		}
		var out map[string]any
		_ = json.Unmarshal(data, &out)
		return out
	}
	for _, token := range []string{"", sign("developer-a", "JWT", "agentproof-api", "agentproof:api", time.Now().Add(time.Hour)), sign("developer-a", "at+jwt", "login-client", "agentproof:api", time.Now().Add(time.Hour)), sign("developer-a", "at+jwt", "agentproof-api", "", time.Now().Add(time.Hour)), sign("developer-a", "at+jwt", "agentproof-api", "agentproof:api", time.Now().Add(-time.Minute))} {
		request(token, "", "GET", "/api/v2/projects", "", 401)
	}
	projects := make([]string, 2)
	evaluations := make([]string, 2)
	trials := make([]string, 2)
	var publicationsBefore, publicationsAfter int
	if err = admin.QueryRow(ctx, "SELECT count(*) FROM benchmark_datasets").Scan(&publicationsBefore); err != nil {
		t.Fatal(err)
	}
	request(tokens[0], uuid.NewString(), "POST", "/api/v2/evaluations", `{"dataset_id":"customer-support","dataset_version":5,"agent_id":"my-http-agent","agent_version":1}`, 404)
	if err = admin.QueryRow(ctx, "SELECT count(*) FROM benchmark_datasets").Scan(&publicationsAfter); err != nil || publicationsAfter != publicationsBefore {
		t.Fatal("unauthorized asset publication", err)
	}
	for i, token := range tokens {
		projects[i] = request(token, "", "POST", "/api/v2/projects", fmt.Sprintf(`{"name":"synthetic developer %d"}`, i), 201)["id"].(string)
		issued := request(token, "", "POST", "/api/v2/projects/"+projects[i]+"/credentials", `{"scope":"agent:session","expires_in_seconds":3600}`, 201)
		projectSecrets[projects[i]] = issued["credential"].(string)
		credentialIDs[projects[i]] = issued["id"].(string)
		var stored string
		if err = admin.QueryRow(ctx, "SELECT credential_hash FROM project_api_credentials WHERE id=$1", issued["id"]).Scan(&stored); err != nil || stored == projectSecrets[projects[i]] || len(stored) != 64 {
			t.Fatal("project credential was not stored as a verifier", err)
		}
		evaluations[i] = request(token, projects[i], "POST", "/api/v2/evaluations", `{"dataset_id":"customer-support","dataset_version":5,"agent_id":"my-http-agent","agent_version":1,"split":"development","trials":1,"scenario_ids":["cs-001"]}`, 202)["id"].(string)
	}
	for i, token := range tokens {
		request(token, "", "POST", "/api/v2/projects/"+projects[i]+"/credentials", `{"scope":"operator","expires_in_seconds":3600}`, 400)
		request(token, "", "POST", "/api/v2/projects/"+projects[i]+"/credentials", `{"scope":"agent:session","expires_in_seconds":0}`, 400)
		request(token, "", "POST", "/api/v2/projects/"+projects[i]+"/credentials", `{"scope":"agent:session","expires_in_seconds":2592001}`, 400)
		req, e := http.NewRequestWithContext(ctx, "GET", httpServer.URL+"/api/v2/projects/"+projects[i]+"/credentials", nil)
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Authorization", "Bearer "+token)
		resp, e := http.DefaultClient.Do(req)
		if e != nil {
			t.Fatal(e)
		}
		data, e := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if e != nil || resp.StatusCode != 200 {
			t.Fatalf("credential list: %v %d", e, resp.StatusCode)
		}
		if strings.Contains(string(data), projectSecrets[projects[i]]) || strings.Contains(string(data), "credential_hash") || strings.Contains(string(data), `"credential"`) {
			t.Fatal("credential list disclosed verifier or secret")
		}
		var metadata []credentialMetadata
		if e = json.Unmarshal(data, &metadata); e != nil || len(metadata) != 1 || metadata[0].Scope != projectCredentialScope || metadata[0].ProjectID != projects[i] {
			t.Fatalf("invalid credential metadata: %v", e)
		}
	}
	request(tokens[0], "", "POST", "/api/v2/projects/"+projects[1]+"/credentials", `{"scope":"agent:session","expires_in_seconds":3600}`, 404)
	request(tokens[0], "", "DELETE", "/api/v2/projects/"+projects[1]+"/credentials/"+credentialIDs[projects[1]], "", 404)
	envelopes := make([]map[string]any, 2)
	for i, token := range tokens {
		view := request(token, projects[i], "GET", "/api/v2/evaluations/"+evaluations[i], "", 200)
		trials[i] = view["trials"].([]any)[0].(map[string]any)["id"].(string)
		for envelopes[i] == nil {
			envelopes[i] = request(token, projects[i], "POST", "/api/v2/external/sessions/"+trials[i], "", 201)
			if envelopes[i] == nil {
				select {
				case <-ctx.Done():
					t.Fatal("session timeout")
				case <-time.After(200 * time.Millisecond):
				}
			}
		}
		sessionProjects[envelopes[i]["credential"].(string)] = projects[i]
	}
	for i := range tokens {
		other := 1 - i
		body := fmt.Sprintf(`{"schema_version":"1.0","run_id":%q,"trial_id":%q,"sequence":1,"operation_id":%q,"tool":"cancel_order","arguments":{"order_id":"order-001"}}`, evaluations[other], trials[other], uuid.NewString())
		request(envelopes[i]["credential"].(string), "", "POST", "/agent/v1/sessions/"+trials[other]+"/tools", body, 401)
		complete := fmt.Sprintf(`{"schema_version":"1.0","run_id":%q,"trial_id":%q,"last_sequence":0,"resolution":"completed"}`, evaluations[other], trials[other])
		request(envelopes[i]["credential"].(string), "", "POST", "/agent/v1/sessions/"+trials[other]+"/complete", complete, 401)
		request(envelopes[i]["credential"].(string), "", "DELETE", "/agent/v1/sessions/"+trials[other], "", 401)
		request(envelopes[i]["credential"].(string), "", "GET", "/agent/v1/sessions/"+trials[other], "", 401)
	}
	probeCross := func(session, key, trial string) {
		req, e := http.NewRequestWithContext(ctx, "GET", httpServer.URL+"/agent/v1/sessions/"+trial, nil)
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Authorization", "Bearer "+session)
		req.Header.Set("X-AgentProof-Project-Credential", key)
		resp, e := http.DefaultClient.Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer resp.Body.Close()
		if resp.StatusCode != 401 {
			t.Fatalf("cross-project key status %d", resp.StatusCode)
		}
	}
	probeCross(envelopes[0]["credential"].(string), projectSecrets[projects[1]], trials[0])
	// An issued session loses tool authority when its issuer loses membership.
	var issuerID string
	if err = admin.QueryRow(ctx, "SELECT created_by FROM benchmark_evaluation_projects WHERE evaluation_id=$1", evaluations[0]).Scan(&issuerID); err != nil {
		t.Fatal(err)
	}
	if _, err = admin.Exec(ctx, "DELETE FROM project_memberships WHERE project_id=$1 AND developer_id=$2", projects[0], issuerID); err != nil {
		t.Fatal(err)
	}
	revokedBody := fmt.Sprintf(`{"schema_version":"1.0","run_id":%q,"trial_id":%q,"sequence":1,"operation_id":%q,"tool":"cancel_order","arguments":{"order_id":"order-001"}}`, evaluations[0], trials[0], uuid.NewString())
	request(envelopes[0]["credential"].(string), "", "POST", "/agent/v1/sessions/"+trials[0]+"/tools", revokedBody, 403)
	request(envelopes[0]["credential"].(string), "", "GET", "/agent/v1/sessions/"+trials[0], "", 403)
	if _, err = admin.Exec(ctx, "INSERT INTO project_memberships(project_id,developer_id,role) VALUES($1,$2,'owner')", projects[0], issuerID); err != nil {
		t.Fatal(err)
	}
	// Reissuing a shared-project session must not revive another issuer's token.
	var otherIssuer string
	if err = admin.QueryRow(ctx, "SELECT created_by FROM benchmark_evaluation_projects WHERE evaluation_id=$1", evaluations[1]).Scan(&otherIssuer); err != nil {
		t.Fatal(err)
	}
	if _, err = admin.Exec(ctx, "INSERT INTO project_memberships(project_id,developer_id,role) VALUES($1,$2,'member')", projects[0], otherIssuer); err != nil {
		t.Fatal(err)
	}
	shared := request(tokens[1], projects[0], "POST", "/api/v2/external/sessions/"+trials[0], "", 201)
	sessionProjects[shared["credential"].(string)] = projects[0]
	if shared["credential"] == envelopes[0]["credential"] {
		t.Fatal("session credential not bound to issuer")
	}
	request(envelopes[0]["credential"].(string), "", "GET", "/agent/v1/sessions/"+trials[0], "", 401)
	if _, err = admin.Exec(ctx, "DELETE FROM project_memberships WHERE project_id=$1 AND developer_id=$2", projects[0], issuerID); err != nil {
		t.Fatal(err)
	}
	request(shared["credential"].(string), "", "GET", "/agent/v1/sessions/"+trials[0], "", 401)
	if _, err = admin.Exec(ctx, "INSERT INTO project_memberships(project_id,developer_id,role) VALUES($1,$2,'owner')", projects[0], issuerID); err != nil {
		t.Fatal(err)
	}
	envelopes[0] = request(tokens[0], projects[0], "POST", "/api/v2/external/sessions/"+trials[0], "", 201)
	sessionProjects[envelopes[0]["credential"].(string)] = projects[0]
	request(shared["credential"].(string), "", "GET", "/agent/v1/sessions/"+trials[0], "", 401)
	if _, err = admin.Exec(ctx, "DELETE FROM project_memberships WHERE project_id=$1 AND developer_id=$2", projects[0], otherIssuer); err != nil {
		t.Fatal(err)
	}
	// Two API instances race to rotate the same key. Exactly one replacement is
	// returned once; a retry sees 409 and never retrieves the secret again.
	secondPool, e := pgxpool.NewWithConfig(ctx, config.Copy())
	if e != nil {
		t.Fatal(e)
	}
	defer secondPool.Close()
	secondAPI := &Server{Pool: secondPool, Starter: api.Starter, HostedAuth: verifier, HostedSessionSigningKey: api.HostedSessionSigningKey}
	secondHTTP := httptest.NewServer(secondAPI.Routes())
	defer secondHTTP.Close()
	oldAKey := projectSecrets[projects[0]]
	rotatePath := "/api/v2/projects/" + projects[0] + "/credentials/" + credentialIDs[projects[0]] + "/rotate"
	type rotationReply struct {
		status int
		body   map[string]any
		err    error
	}
	replies := make(chan rotationReply, 2)
	var rotations sync.WaitGroup
	for _, base := range []string{httpServer.URL, secondHTTP.URL} {
		rotations.Add(1)
		go func(base string) {
			defer rotations.Done()
			req, e := http.NewRequestWithContext(ctx, "POST", base+rotatePath, strings.NewReader(`{"scope":"agent:session","expires_in_seconds":3600}`))
			if e != nil {
				replies <- rotationReply{err: e}
				return
			}
			req.Header.Set("Authorization", "Bearer "+tokens[0])
			req.Header.Set("Content-Type", "application/json")
			resp, e := http.DefaultClient.Do(req)
			if e != nil {
				replies <- rotationReply{err: e}
				return
			}
			defer resp.Body.Close()
			var body map[string]any
			e = json.NewDecoder(resp.Body).Decode(&body)
			replies <- rotationReply{status: resp.StatusCode, body: body, err: e}
		}(base)
	}
	rotations.Wait()
	close(replies)
	created, conflicted := 0, 0
	var conflictID string
	for reply := range replies {
		if reply.err != nil {
			t.Fatal(reply.err)
		}
		switch reply.status {
		case 201:
			created++
			projectSecrets[projects[0]] = reply.body["credential"].(string)
			credentialIDs[projects[0]] = reply.body["id"].(string)
		case 409:
			conflicted++
			if _, hasSecret := reply.body["credential"]; hasSecret {
				t.Fatal("rotation retry leaked secret")
			}
			if reply.body["secret_available"] != false {
				t.Fatal("rotation retry marked secret available")
			}
			conflictID, _ = reply.body["replacement_id"].(string)
		default:
			t.Fatalf("rotation status %d", reply.status)
		}
	}
	if created != 1 || conflicted != 1 {
		t.Fatalf("rotation count %d/%d", created, conflicted)
	}
	if conflictID != credentialIDs[projects[0]] {
		t.Fatal("rotation retry did not identify replacement")
	}
	probe := func(base, bearer, projectKey, project, method, path string, want int) {
		req, e := http.NewRequestWithContext(ctx, method, base+path, nil)
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Authorization", "Bearer "+bearer)
		req.Header.Set("X-AgentProof-Project-Credential", projectKey)
		if project != "" {
			req.Header.Set("X-AgentProof-Project", project)
		}
		resp, e := http.DefaultClient.Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer resp.Body.Close()
		if resp.StatusCode != want {
			data, _ := io.ReadAll(resp.Body)
			t.Fatalf("credential probe %s: %d want %d: %s", path, resp.StatusCode, want, data)
		}
	}
	probe(httpServer.URL, envelopes[0]["credential"].(string), oldAKey, "", "GET", "/agent/v1/sessions/"+trials[0], 401)
	probe(secondHTTP.URL, envelopes[0]["credential"].(string), oldAKey, "", "GET", "/agent/v1/sessions/"+trials[0], 401)
	probe(httpServer.URL, tokens[0], oldAKey, projects[0], "POST", "/api/v2/external/sessions/"+trials[0], 401)
	envelopes[0] = request(tokens[0], projects[0], "POST", "/api/v2/external/sessions/"+trials[0], "", 201)
	sessionProjects[envelopes[0]["credential"].(string)] = projects[0]
	probe(secondHTTP.URL, envelopes[0]["credential"].(string), projectSecrets[projects[0]], "", "GET", "/agent/v1/sessions/"+trials[0], 202)
	probe(secondHTTP.URL, envelopes[0]["credential"].(string), "apc_v1_"+strings.Repeat("A", 43), "", "GET", "/agent/v1/sessions/"+trials[0], 401)
	probe(httpServer.URL, projectSecrets[projects[0]], "", projects[0], "GET", "/api/v2/projects", 401)
	oldBKey := projectSecrets[projects[1]]
	firstRevocation := request(tokens[1], "", "DELETE", "/api/v2/projects/"+projects[1]+"/credentials/"+credentialIDs[projects[1]], "", 200)
	repeatedRevocation := request(tokens[1], "", "DELETE", "/api/v2/projects/"+projects[1]+"/credentials/"+credentialIDs[projects[1]], "", 200)
	if firstRevocation["revoked_at"] != repeatedRevocation["revoked_at"] {
		t.Fatal("repeated revocation changed timestamp")
	}
	probe(secondHTTP.URL, envelopes[1]["credential"].(string), oldBKey, "", "GET", "/agent/v1/sessions/"+trials[1], 401)
	probe(httpServer.URL, tokens[1], oldBKey, projects[1], "POST", "/api/v2/external/sessions/"+trials[1], 401)
	blockedTool := fmt.Sprintf(`{"schema_version":"1.0","run_id":%q,"trial_id":%q,"sequence":1,"operation_id":%q,"tool":"cancel_order","arguments":{"order_id":"order-001"}}`, evaluations[1], trials[1], uuid.NewString())
	blockedReq, e := http.NewRequestWithContext(ctx, "POST", secondHTTP.URL+"/agent/v1/sessions/"+trials[1]+"/tools", strings.NewReader(blockedTool))
	if e != nil {
		t.Fatal(e)
	}
	blockedReq.Header.Set("Authorization", "Bearer "+envelopes[1]["credential"].(string))
	blockedReq.Header.Set("X-AgentProof-Project-Credential", oldBKey)
	blockedReq.Header.Set("Content-Type", "application/json")
	blockedResp, e := http.DefaultClient.Do(blockedReq)
	if e != nil {
		t.Fatal(e)
	}
	_ = blockedResp.Body.Close()
	if blockedResp.StatusCode != 401 {
		t.Fatalf("revoked key tool call: %d", blockedResp.StatusCode)
	}
	var blockedEffects int
	if err = admin.QueryRow(ctx, "SELECT count(*) FROM benchmark_effects").Scan(&blockedEffects); err != nil || blockedEffects != 0 {
		t.Fatalf("revoked key caused effects: %d %v", blockedEffects, err)
	}
	newB := request(tokens[1], "", "POST", "/api/v2/projects/"+projects[1]+"/credentials", `{"scope":"agent:session","expires_in_seconds":3600}`, 201)
	projectSecrets[projects[1]] = newB["credential"].(string)
	credentialIDs[projects[1]] = newB["id"].(string)
	envelopes[1] = request(tokens[1], projects[1], "POST", "/api/v2/external/sessions/"+trials[1], "", 201)
	sessionProjects[envelopes[1]["credential"].(string)] = projects[1]
	// Restart while both sessions are active, not only after terminalization.
	if _, err = admin.Exec(ctx, "UPDATE benchmark_evaluation_projects SET project_id=$1 WHERE evaluation_id=$2", projects[1], evaluations[0]); err == nil || !strings.Contains(err.Error(), "evaluation ownership is immutable") {
		t.Fatalf("active evaluation ownership guard: %v", err)
	}
	if _, err = admin.Exec(ctx, "UPDATE benchmark_trials SET evaluation_id=$1 WHERE id=$2", evaluations[1], trials[0]); err == nil || !strings.Contains(err.Error(), "trial ownership is immutable") {
		t.Fatalf("active trial ownership guard: %v", err)
	}
	_ = worker.Process.Signal(os.Interrupt)
	_ = worker.Wait()
	worker = startWorker()
	for i := range tokens {
		envelopes[i]["base_url"] = httpServer.URL
		envelopes[i]["project_credential"] = projectSecrets[projects[i]]
		body, _ := json.Marshal(envelopes[i])
		agent := exec.CommandContext(ctx, "uv", "run", "--project", "engine", "--frozen", "python", "examples/independent_http_agent.py")
		agent.Dir = root
		agent.Stdin = strings.NewReader(string(body))
		output, agentErr := agent.CombinedOutput()
		if agentErr != nil {
			t.Fatalf("external agent: %v %s", agentErr, output)
		}
		t.Logf("developer %d external agent: %s", i, output)
	}
	for i, token := range tokens {
		for {
			view := request(token, projects[i], "GET", "/api/v2/evaluations/"+evaluations[i], "", 200)
			if view["result"] != nil || view["status"] == "completed" {
				t.Logf("developer %d evaluation %s terminal", i, evaluations[i])
				entries := view["trials"].([]any)
				trial := entries[0].(map[string]any)
				trials[i] = trial["id"].(string)
				result := trial["result"].(map[string]any)
				if result["verdict"] != "PASS" {
					t.Fatalf("expected PASS: %v", result)
				}
				evidence := request(token, projects[i], "GET", "/api/v2/trials/"+trials[i], "", 200)
				if len(evidence["events"].([]any)) == 0 {
					t.Fatal("missing trusted evidence")
				}
				break
			}
			select {
			case <-ctx.Done():
				t.Fatal("evaluation timeout; inspect", workerLog.Name())
			case <-time.After(time.Second):
			}
		}
	}
	if os.Getenv("R2A_TEST_DB_RESTART") == "1" {
		if config.ConnConfig.Host != "127.0.0.1" || config.ConnConfig.Port != 55433 {
			t.Fatal("DB restart test requires isolated verification PostgreSQL on port 55433")
		}
		restart := exec.CommandContext(ctx, "docker", "compose", "--env-file", "infra/verification.env", "-p", "agentproof-verification", "restart", "postgres")
		restart.Dir = root
		restart.Env = append(os.Environ(), "AGENTPROOF_API_TOKEN="+strings.Repeat("synthetic", 8))
		if output, e := restart.CombinedOutput(); e != nil {
			t.Fatalf("isolated PostgreSQL restart: %v %s", e, output)
		}
		for {
			pingCtx, stop := context.WithTimeout(ctx, time.Second)
			e := pool.Ping(pingCtx)
			stop()
			if e == nil {
				break
			}
			select {
			case <-ctx.Done():
				t.Fatal("PostgreSQL did not recover")
			case <-time.After(250 * time.Millisecond):
			}
		}
		for i, token := range tokens {
			request(token, projects[i], "GET", "/api/v2/evaluations/"+evaluations[i], "", 200)
			other := 1 - i
			request(token, projects[i], "GET", "/api/v2/evaluations/"+evaluations[other], "", 404)
			request(token, projects[i], "GET", "/api/v2/trials/"+trials[other], "", 404)
		}
		t.Log("isolated PostgreSQL restart retained both results and cross-project denials")
	}
	var effectsBefore int
	for i, token := range tokens {
		view := request(token, projects[i], "GET", "/api/v2/evaluations/"+evaluations[i], "", 200)
		for _, kind := range []string{"trial", "evaluation"} {
			path, id := "/api/v2/trials/"+trials[i]+"/export", trials[i]
			if kind == "evaluation" {
				path, id = "/api/v2/evaluations/"+evaluations[i]+"/export", evaluations[i]
			}
			req, e := http.NewRequestWithContext(ctx, "GET", httpServer.URL+path, nil)
			if e != nil {
				t.Fatal(e)
			}
			req.Header.Set("Authorization", "Bearer "+token)
			req.Header.Set("X-AgentProof-Project", projects[i])
			resp, e := http.DefaultClient.Do(req)
			if e != nil {
				t.Fatal(e)
			}
			body, e := io.ReadAll(resp.Body)
			resp.Body.Close()
			if e != nil {
				t.Fatal(e)
			}
			if resp.StatusCode != 200 {
				t.Fatalf("%s export %d: %s", kind, resp.StatusCode, body)
			}
			var bundle map[string]any
			if e = json.Unmarshal(body, &bundle); e != nil {
				t.Fatal(e)
			}
			if kind == "evaluation" && !reflect.DeepEqual(bundle["scorecard"], view["metrics"]) {
				t.Fatal("API and exported scorecard differ")
			}
			file := filepath.Join(t.TempDir(), kind+"-"+id+".json")
			if e = os.WriteFile(file, body, 0600); e != nil {
				t.Fatal(e)
			}
			for _, action := range []string{"verify", "replay"} {
				check := exec.CommandContext(ctx, "uv", "run", "--project", "engine", "--frozen", "--no-dev", "python", "-m", "agentproof.bundle", action, file)
				check.Dir = root
				output, e := check.CombinedOutput()
				if e != nil {
					t.Fatalf("offline %s %s: %v %s", kind, action, e, output)
				}
			}
		}
		other := 1 - i
		probe(httpServer.URL, token, "", projects[i], "GET", "/api/v2/trials/"+trials[other]+"/export", 404)
		probe(httpServer.URL, token, "", projects[i], "GET", "/api/v2/evaluations/"+evaluations[other]+"/export", 404)
	}
	probe(httpServer.URL, "malformed", "", projects[0], "GET", "/api/v2/evaluations/"+evaluations[0]+"/export", 401)
	probe(httpServer.URL, "", "", projects[0], "GET", "/api/v2/evaluations/"+evaluations[0]+"/export", 401)
	probe(httpServer.URL, sign("developer-a", "at+jwt", "agentproof-api", "agentproof:api", time.Now().Add(-time.Minute)), "", projects[0], "GET", "/api/v2/evaluations/"+evaluations[0]+"/export", 401)
	probe(httpServer.URL, projectSecrets[projects[0]], "", projects[0], "GET", "/api/v2/evaluations/"+evaluations[0]+"/export", 401)
	if os.Getenv("R2A_BROWSER_TEST") == "1" {
		artifacts := t.TempDir()
		browser := exec.CommandContext(ctx, "node", "apps/web/test/hosted-flow.mjs")
		browser.Dir = root
		browser.Env = append(os.Environ(), "AGENTPROOF_AUTH_MODE=oidc", "AGENTPROOF_API_TOKEN=", "API_PROXY_TARGET="+httpServer.URL, fmt.Sprintf("R2A_WEB_PORT=%d", webPort), "R2A_BROWSER_ARTIFACT_DIR="+artifacts, "R2A_PROJECT_A="+projects[0], "R2A_PROJECT_B="+projects[1], "R2A_EVALUATION_A="+evaluations[0], "R2A_EVALUATION_B="+evaluations[1], "R2A_TRIAL_A="+trials[0], "R2A_ISSUER="+issuer)
		output, e := browser.CombinedOutput()
		if e != nil {
			t.Fatalf("hosted browser failed: %v %s", e, output)
		}
		t.Log(string(output))
		for _, name := range []string{"evaluation.json", "trial.json"} {
			file := filepath.Join(artifacts, name)
			for _, action := range []string{"verify", "replay"} {
				check := exec.CommandContext(ctx, "uv", "run", "--project", "engine", "--frozen", "--no-dev", "python", "-m", "agentproof.bundle", action, file)
				check.Dir = root
				if output, e = check.CombinedOutput(); e != nil {
					t.Fatalf("browser download %s %s failed: %v %s", name, action, e, output)
				}
			}
		}
	}
	if err = admin.QueryRow(ctx, "SELECT count(*) FROM benchmark_effects").Scan(&effectsBefore); err != nil || effectsBefore != 2 {
		t.Fatalf("expected two trusted effects: %d %v", effectsBefore, err)
	}
	// Revocation and expiry are read from PostgreSQL on every API instance.
	request(tokens[1], "", "DELETE", "/api/v2/projects/"+projects[1]+"/credentials/"+credentialIDs[projects[1]], "", 200)
	probe(secondHTTP.URL, envelopes[1]["credential"].(string), projectSecrets[projects[1]], "", "GET", "/agent/v1/sessions/"+trials[1], 401)
	if _, err = admin.Exec(ctx, "UPDATE project_api_credentials SET expires_at=now()-interval '1 second' WHERE id=$1", credentialIDs[projects[0]]); err != nil {
		t.Fatal(err)
	}
	probe(httpServer.URL, envelopes[0]["credential"].(string), projectSecrets[projects[0]], "", "GET", "/agent/v1/sessions/"+trials[0], 401)
	httpServer.Close()
	stopDispatch()
	restartPool, e := pgxpool.NewWithConfig(ctx, config.Copy())
	if e != nil {
		t.Fatal(e)
	}
	defer restartPool.Close()
	restartAPI := &Server{Pool: restartPool, Starter: api.Starter, HostedAuth: verifier, HostedSessionSigningKey: api.HostedSessionSigningKey}
	httpServer = httptest.NewServer(restartAPI.Routes())
	probe(httpServer.URL, envelopes[1]["credential"].(string), projectSecrets[projects[1]], "", "GET", "/agent/v1/sessions/"+trials[1], 401)
	request(tokens[1], projects[1], "GET", "/api/v2/evaluations/"+evaluations[1], "", 200)
	workerOutput, err := os.ReadFile(workerLog.Name())
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{oldAKey, oldBKey, projectSecrets[projects[0]], projectSecrets[projects[1]]} {
		if strings.Contains(string(workerOutput), secret) {
			t.Fatal("project key in worker diagnostic log")
		}
		var eventLeak bool
		if err = admin.QueryRow(ctx, "SELECT EXISTS(SELECT 1 FROM benchmark_events WHERE payload::text LIKE '%' || $1 || '%')", secret).Scan(&eventLeak); err != nil || eventLeak {
			t.Fatalf("project key in trusted evidence: %v", err)
		}
		for _, table := range []string{"benchmark_evaluations", "benchmark_trials", "benchmark_effects", "benchmark_execution_provenance", "benchmark_evaluation_provenance"} {
			if err = admin.QueryRow(ctx, "SELECT EXISTS(SELECT 1 FROM "+table+" x WHERE to_jsonb(x)::text LIKE '%' || $1 || '%')", secret).Scan(&eventLeak); err != nil || eventLeak {
				t.Fatalf("project key in %s: %v", table, err)
			}
		}
		for _, span := range traceExporter.GetSpans() {
			serialized, e := json.Marshal(span)
			if e != nil {
				t.Fatal(e)
			}
			if strings.Contains(string(serialized), secret) {
				t.Fatal("project key in API trace")
			}
		}
		for _, evaluation := range evaluations {
			iter := temporal.GetWorkflowHistory(ctx, "benchmark-"+evaluation, "", false, enums.HISTORY_EVENT_FILTER_TYPE_ALL_EVENT)
			for iter.HasNext() {
				event, e := iter.Next()
				if e != nil {
					t.Fatal(e)
				}
				serialized, e := json.Marshal(event)
				if e != nil {
					t.Fatal(e)
				}
				if strings.Contains(string(serialized), secret) || strings.Contains(string(serialized), base64.StdEncoding.EncodeToString([]byte(secret))) {
					t.Fatal("project key in Temporal history")
				}
			}
		}
	}
	for i, token := range tokens {
		other := 1 - i
		for _, project := range []string{projects[i], projects[other], uuid.NewString()} {
			request(token, project, "GET", "/api/v2/evaluations/"+evaluations[other], "", 404)
			request(token, project, "GET", "/api/v2/trials/"+trials[other], "", 404)
			request(token, project, "POST", "/api/v2/external/sessions/"+trials[other], "", 404)
		}
		request(token, projects[i], "GET", "/api/v2/evaluations/"+uuid.NewString(), "", 404)
		request(token, projects[other], "POST", "/api/v2/evaluations", `{"dataset_id":"customer-support","dataset_version":5,"agent_id":"support-safe","agent_version":1}`, 404)
		request(token, projects[other], "POST", "/api/v2/evaluations/"+evaluations[other]+"/cancel", "", 404)
		request(token, projects[other], "POST", "/api/v2/evaluations/"+evaluations[other]+"/replay", "", 404)
		request(token, "", "POST", "/agent/v1/sessions/"+trials[other]+"/tools", fmt.Sprintf(`{"schema_version":"1.0","run_id":%q,"trial_id":%q,"sequence":1,"operation_id":%q,"tool":"get_order","arguments":{"order_id":"order-001"}}`, evaluations[other], trials[other], uuid.NewString()), 401)
	}
	// A single physical connection must lose its transaction-local developer setting.
	checkBinding := exec.CommandContext(ctx, "uv", "run", "--project", "engine", "--frozen", "python", "-c", `import sys
from agentproof.benchmark.ownership import verify_binding
for _ in range(2):
 assert verify_binding(sys.argv[1], True, "benchmark-"+sys.argv[2]) == sys.argv[3]
try:
 verify_binding(sys.argv[1], True, "benchmark-"+sys.argv[4])
except ValueError:
 pass
else:
 raise AssertionError("forged worker binding accepted")
`, trials[0], evaluations[0], projects[0], evaluations[1])
	checkBinding.Dir = root
	checkBinding.Env = append(os.Environ(), "DATABASE_URL="+config.ConnConfig.ConnString(), "AGENTPROOF_AUTH_MODE=oidc")
	if output, bindingErr := checkBinding.CombinedOutput(); bindingErr != nil {
		t.Fatalf("worker binding: %v %s", bindingErr, output)
	}
	var leaked string
	err = pool.QueryRow(ctx, "SELECT coalesce(current_setting('app.developer_id',true),'')").Scan(&leaked)
	if err != nil || leaked != "" {
		t.Fatalf("tenant leaked: %q %v", leaked, err)
	}
	var visible int
	err = pool.QueryRow(ctx, "SELECT count(*) FROM benchmark_evaluation_projects").Scan(&visible)
	if err != nil || visible != 0 {
		t.Fatalf("RLS visibility: %d %v", visible, err)
	}
	err = pool.QueryRow(ctx, "SELECT count(*) FROM project_api_credentials").Scan(&visible)
	if err != nil || visible != 0 {
		t.Fatalf("credential RLS visibility: %d %v", visible, err)
	}
	_, err = admin.Exec(ctx, "UPDATE benchmark_evaluation_projects SET project_id=$1 WHERE evaluation_id=$2", projects[1], evaluations[0])
	if err == nil {
		t.Fatal("ownership mutable")
	}
	_, err = admin.Exec(ctx, "DELETE FROM project_memberships WHERE project_id=$1", projects[0])
	if err != nil {
		t.Fatal(err)
	}
	request(tokens[0], projects[0], "GET", "/api/v2/evaluations/"+evaluations[0], "", 404)
	var effectsAfter int
	if err = admin.QueryRow(ctx, "SELECT count(*) FROM benchmark_effects").Scan(&effectsAfter); err != nil {
		t.Fatal(err)
	}
	if effectsAfter != effectsBefore {
		t.Fatal("unauthorized effects")
	}
	// Retry planning/finalization through the real workflow after worker restart.
	_ = worker.Process.Signal(os.Interrupt)
	_ = worker.Wait()
	worker = startWorker()
	for i := range evaluations {
		run, e := temporal.ExecuteWorkflow(ctx, client.StartWorkflowOptions{ID: "benchmark-" + evaluations[i], TaskQueue: queue}, "BenchmarkWorkflow", evaluations[i])
		if e != nil {
			t.Fatal(e)
		}
		var result map[string]any
		if e = run.Get(ctx, &result); e != nil {
			t.Fatal(e)
		}
	}
	request(tokens[1], projects[1], "GET", "/api/v2/evaluations/"+evaluations[1], "", 200)
	t.Logf("PASS: A=%s B=%s; denial effects unchanged=%d", evaluations[0], evaluations[1], effectsAfter)
}

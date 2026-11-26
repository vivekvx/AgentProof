package server

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/go-jose/go-jose/v4"
)

func TestBrowserOIDCSessionAndCSRF(t *testing.T) {
	pool := auditStudyDatabase(t)
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	var issuer, callback, nonce, challenge string
	validAccess := true
	validNonce := true
	sign := func(kind, audience, subject string, expiry time.Time, extra map[string]any) string {
		claims := map[string]any{"iss": issuer, "aud": audience, "sub": subject, "exp": expiry.Unix(), "iat": time.Now().Unix()}
		for k, v := range extra {
			claims[k] = v
		}
		body, _ := json.Marshal(claims)
		signer, e := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: key}, (&jose.SignerOptions{}).WithType(jose.ContentType(kind)).WithHeader(jose.HeaderKey("kid"), "browser-test"))
		if e != nil {
			t.Fatal(e)
		}
		signed, e := signer.Sign(body)
		if e != nil {
			t.Fatal(e)
		}
		out, e := signed.CompactSerialize()
		if e != nil {
			t.Fatal(e)
		}
		return out
	}
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/keys":
			_ = json.NewEncoder(w).Encode(jose.JSONWebKeySet{Keys: []jose.JSONWebKey{{Key: &key.PublicKey, KeyID: "browser-test", Algorithm: "RS256", Use: "sig"}}})
		case "/authorize":
			if r.URL.Query().Get("code_challenge_method") != "S256" || r.URL.Query().Get("audience") != "agentproof-api" {
				t.Error("missing PKCE or audience")
			}
			nonce = r.URL.Query().Get("nonce")
			challenge = r.URL.Query().Get("code_challenge")
			callback = r.URL.Query().Get("redirect_uri")
			redirect, _ := url.Parse(callback)
			q := redirect.Query()
			q.Set("state", r.URL.Query().Get("state"))
			q.Set("code", "synthetic-code")
			redirect.RawQuery = q.Encode()
			http.Redirect(w, r, redirect.String(), 302)
		case "/token":
			_ = r.ParseForm()
			proof := sha256.Sum256([]byte(r.Form.Get("code_verifier")))
			if r.Form.Get("code") != "synthetic-code" || base64.RawURLEncoding.EncodeToString(proof[:]) != challenge {
				t.Error("invalid code exchange")
			}
			audience := "agentproof-api"
			if !validAccess {
				audience = "wrong-audience"
			}
			idNonce := nonce
			if !validNonce {
				idNonce = "wrong-nonce"
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"access_token": sign("at+jwt", audience, "developer-a", time.Now().Add(time.Hour), map[string]any{"scope": "agentproof:api"}), "id_token": sign("JWT", "browser-client", "developer-a", time.Now().Add(time.Hour), map[string]any{"nonce": idNonce}), "token_type": "Bearer", "expires_in": 3600})
		default:
			_ = json.NewEncoder(w).Encode(map[string]any{"issuer": issuer, "jwks_uri": issuer + "/keys", "authorization_endpoint": issuer + "/authorize", "token_endpoint": issuer + "/token", "id_token_signing_alg_values_supported": []string{"RS256"}})
		}
	}))
	defer provider.Close()
	issuer = provider.URL
	verifier, err := NewOIDCVerifier(context.Background(), issuer, "agentproof-api")
	if err != nil {
		t.Fatal(err)
	}
	s := &Server{Pool: pool, HostedAuth: verifier, BrowserAuth: &BrowserAuth{OIDC: verifier, ClientID: "browser-client", ClientSecret: "synthetic-secret", APIAudience: "agentproof-api"}}
	app := httptest.NewServer(s.Routes())
	defer app.Close()
	s.BrowserAuth.Origin = app.URL
	jar, _ := cookiejar.New(nil)
	client := &http.Client{Jar: jar}
	unauth, err := client.Get(app.URL + "/api/v2/projects")
	if err != nil {
		t.Fatal(err)
	}
	unauth.Body.Close()
	if unauth.StatusCode != 401 {
		t.Fatal("unauthenticated route accepted")
	}
	response, err := client.Get(app.URL + "/auth/login")
	if err != nil {
		t.Fatal(err)
	}
	if response.Request.URL.String() != app.URL+"/" {
		t.Fatalf("callback did not clean URL: %s", response.Request.URL)
	}
	response.Body.Close()
	response, err = client.Get(app.URL + "/auth/session")
	if err != nil {
		t.Fatal(err)
	}
	if response.StatusCode != 200 {
		t.Fatalf("session status %d", response.StatusCode)
	}
	var session map[string]string
	_ = json.NewDecoder(response.Body).Decode(&session)
	response.Body.Close()
	if session["subject"] != "developer-a" || len(session["csrf_token"]) != 64 {
		t.Fatal("incorrect session")
	}
	for _, tc := range []struct {
		name, origin, csrf string
		status             int
	}{
		{"missing", "", session["csrf_token"], 403},
		{"wrong origin", "https://attacker.test", session["csrf_token"], 403},
		{"wrong csrf", app.URL, "wrong", 403},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req, _ := http.NewRequest("POST", app.URL+"/api/v2/projects", strings.NewReader(`{"name":"Example"}`))
			req.Header.Set("Origin", tc.origin)
			req.Header.Set("X-AgentProof-CSRF", tc.csrf)
			req.Header.Set("Content-Type", "application/json")
			res, e := client.Do(req)
			if e != nil {
				t.Fatal(e)
			}
			res.Body.Close()
			if res.StatusCode != tc.status {
				t.Fatalf("status %d", res.StatusCode)
			}
		})
	}
	req, _ := http.NewRequest("POST", app.URL+"/api/v2/projects", strings.NewReader(`{"name":"Example"}`))
	req.Header.Set("Origin", app.URL)
	req.Header.Set("X-AgentProof-CSRF", session["csrf_token"])
	req.Header.Set("Content-Type", "application/json")
	response, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 201 {
		t.Fatalf("authorized project status %d", response.StatusCode)
	}
	req, _ = http.NewRequest("POST", app.URL+"/auth/logout", nil)
	req.Header.Set("Origin", app.URL)
	req.Header.Set("X-AgentProof-CSRF", session["csrf_token"])
	response, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 204 {
		t.Fatalf("logout status %d", response.StatusCode)
	}
	response, err = client.Get(app.URL + "/auth/session")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatalf("logout retained session: %d", response.StatusCode)
	}
	validAccess = false
	response, err = client.Get(app.URL + "/auth/login")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatalf("wrong-audience login: %d", response.StatusCode)
	}
	response, err = client.Get(app.URL + "/auth/session")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatal("invalid login established a session")
	}
	validAccess = true
	validNonce = false
	response, err = client.Get(app.URL + "/auth/login")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatalf("wrong-nonce login: %d", response.StatusCode)
	}
	validNonce = true
	noRedirect := &http.Client{Jar: jar, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	challengeResponse, err := noRedirect.Get(app.URL + "/auth/login")
	if err != nil {
		t.Fatal(err)
	}
	challengeResponse.Body.Close()
	if challengeResponse.StatusCode != 302 {
		t.Fatal("login challenge was not issued")
	}
	wrongState := strings.Repeat("A", 43)
	request, err := http.NewRequest("GET", app.URL+"/auth/callback?state="+wrongState+"&code=synthetic-code", nil)
	if err != nil {
		t.Fatal(err)
	}
	response, err = client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 400 {
		t.Fatalf("wrong-state callback: %d", response.StatusCode)
	}
	authorizationURL, e := url.Parse(challengeResponse.Header.Get("Location"))
	if e != nil {
		t.Fatal(e)
	}
	validState := authorizationURL.Query().Get("state")
	wrongBrowser, e := http.NewRequest("GET", app.URL+"/auth/callback?state="+validState+"&code=synthetic-code", nil)
	if e != nil {
		t.Fatal(e)
	}
	wrongBrowser.Header.Set("Cookie", challengeCookie+"="+strings.Repeat("B", 43))
	wrongReply, e := http.DefaultClient.Do(wrongBrowser)
	if e != nil {
		t.Fatal(e)
	}
	wrongReply.Body.Close()
	if wrongReply.StatusCode != 400 {
		t.Fatalf("wrong-browser callback: %d", wrongReply.StatusCode)
	}
	response, err = client.Get(authorizationURL.String())
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.Request.URL.String() != app.URL+"/" {
		t.Fatal("wrong browser consumed legitimate challenge")
	}
	response, err = client.Get(app.URL + "/auth/login")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.Request.URL.String() != app.URL+"/" {
		t.Fatal("re-authentication failed")
	}
	response, err = client.Get(app.URL + "/auth/session")
	if err != nil {
		t.Fatal(err)
	}
	var activeSession map[string]string
	if err = json.NewDecoder(response.Body).Decode(&activeSession); err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if _, err = pool.Exec(context.Background(), `CREATE FUNCTION test_reject_browser_delete() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic delete failure'; END $$`); err != nil {
		t.Fatal(err)
	}
	if _, err = pool.Exec(context.Background(), `CREATE TRIGGER test_reject_browser_delete BEFORE DELETE ON hosted_browser_sessions FOR EACH ROW EXECUTE FUNCTION test_reject_browser_delete()`); err != nil {
		t.Fatal(err)
	}
	logoutRequest, err := http.NewRequest("POST", app.URL+"/auth/logout", nil)
	if err != nil {
		t.Fatal(err)
	}
	logoutRequest.Header.Set("Origin", app.URL)
	logoutRequest.Header.Set("X-AgentProof-CSRF", activeSession["csrf_token"])
	response, err = client.Do(logoutRequest)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 503 {
		t.Fatalf("failed logout reported success: %d", response.StatusCode)
	}
	response, err = client.Get(app.URL + "/auth/session")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 200 {
		t.Fatal("failed logout cleared a live session")
	}
	if _, err = pool.Exec(context.Background(), `DROP TRIGGER test_reject_browser_delete ON hosted_browser_sessions`); err != nil {
		t.Fatal(err)
	}
	if _, err = pool.Exec(context.Background(), `DROP FUNCTION test_reject_browser_delete()`); err != nil {
		t.Fatal(err)
	}
	if _, err = pool.Exec(context.Background(), "UPDATE hosted_browser_sessions SET expires_at=now()-interval '1 second'"); err != nil {
		t.Fatal(err)
	}
	response, err = client.Get(app.URL + "/auth/session")
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatal("expired session accepted")
	}
}

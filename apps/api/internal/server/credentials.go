package server

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

const projectCredentialScope = "agent:session"

type credentialMetadata struct {
	ID          string     `json:"id"`
	ProjectID   string     `json:"project_id"`
	Scope       string     `json:"scope"`
	CreatedAt   time.Time  `json:"created_at"`
	ExpiresAt   time.Time  `json:"expires_at"`
	RevokedAt   *time.Time `json:"revoked_at"`
	RotatedFrom *string    `json:"rotated_from,omitempty"`
}

func credentialSecret() (string, string, error) {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", "", err
	}
	secret := "apc_v1_" + base64.RawURLEncoding.EncodeToString(raw)
	digest := sha256.Sum256([]byte(secret))
	return secret, hex.EncodeToString(digest[:]), nil
}

func credentialDigest(secret string) (string, bool) {
	if !strings.HasPrefix(secret, "apc_v1_") {
		return "", false
	}
	raw, err := base64.RawURLEncoding.DecodeString(strings.TrimPrefix(secret, "apc_v1_"))
	if err != nil || len(raw) != 32 {
		return "", false
	}
	digest := sha256.Sum256([]byte(secret))
	return hex.EncodeToString(digest[:]), true
}

func readCredentialExpiry(w http.ResponseWriter, r *http.Request) (time.Time, bool) {
	r.Body = http.MaxBytesReader(w, r.Body, 1024)
	var input struct {
		ExpiresInSeconds int    `json:"expires_in_seconds"`
		Scope            string `json:"scope"`
	}
	d := json.NewDecoder(r.Body)
	d.DisallowUnknownFields()
	if d.Decode(&input) != nil || d.Decode(&struct{}{}) != io.EOF || input.Scope != projectCredentialScope || input.ExpiresInSeconds < 300 || input.ExpiresInSeconds > 30*24*3600 {
		problem(w, http.StatusBadRequest, "scope must be agent:session and expiry must be 300 seconds to 30 days")
		return time.Time{}, false
	}
	return time.Now().UTC().Add(time.Duration(input.ExpiresInSeconds) * time.Second), true
}

// Owner checks and credential writes share one transaction and one local tenant setting.
func (s *Server) credentialOwnerTx(w http.ResponseWriter, r *http.Request) (pgx.Tx, string, string, bool) {
	if s.HostedAuth == nil {
		problem(w, 404, "project credentials require hosted authentication")
		return nil, "", "", false
	}
	projectID := chi.URLParam(r, "id")
	if _, err := uuid.Parse(projectID); err != nil {
		problem(w, 400, "invalid project ID")
		return nil, "", "", false
	}
	p, ok := s.hostedPrincipal(w, r)
	if !ok {
		return nil, "", "", false
	}
	tx, err := s.Pool.Begin(r.Context())
	if err != nil {
		problem(w, 503, "database unavailable")
		return nil, "", "", false
	}
	developer, err := s.identity(r.Context(), tx, p)
	if err == nil {
		err = setDeveloper(r.Context(), tx, developer)
	}
	var allowed bool
	if err == nil {
		err = tx.QueryRow(r.Context(), "SELECT credential_owner_lock($1,$2)", projectID, developer).Scan(&allowed)
	}
	if err != nil {
		_ = tx.Rollback(r.Context())
		problem(w, 503, "cannot verify credential ownership")
		return nil, "", "", false
	}
	if !allowed {
		_ = tx.Rollback(r.Context())
		problem(w, 404, "project not found")
		return nil, "", "", false
	}
	return tx, projectID, developer, true
}

func (s *Server) createProjectCredential(w http.ResponseWriter, r *http.Request) {
	expires, ok := readCredentialExpiry(w, r)
	if !ok {
		return
	}
	tx, projectID, developer, ok := s.credentialOwnerTx(w, r)
	if !ok {
		return
	}
	defer tx.Rollback(r.Context())
	secret, digest, err := credentialSecret()
	if err != nil {
		problem(w, 503, "cannot issue credential")
		return
	}
	id := uuid.NewString()
	var created time.Time
	err = tx.QueryRow(r.Context(), "INSERT INTO project_api_credentials(id,project_id,credential_hash,created_by,expires_at,permission_scope) VALUES($1,$2,$3,$4,$5,$6) RETURNING created_at", id, projectID, digest, developer, expires, projectCredentialScope).Scan(&created)
	if err != nil || tx.Commit(r.Context()) != nil {
		problem(w, 503, "cannot issue credential")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	respond(w, 201, map[string]any{"id": id, "project_id": projectID, "scope": projectCredentialScope, "created_at": created, "expires_at": expires, "credential": secret})
}

func (s *Server) listProjectCredentials(w http.ResponseWriter, r *http.Request) {
	tx, projectID, _, ok := s.credentialOwnerTx(w, r)
	if !ok {
		return
	}
	defer tx.Rollback(r.Context())
	rows, err := tx.Query(r.Context(), "SELECT id,project_id,permission_scope,created_at,expires_at,revoked_at,rotated_from FROM project_api_credentials WHERE project_id=$1 ORDER BY created_at,id", projectID)
	if err != nil {
		problem(w, 503, "cannot list credentials")
		return
	}
	defer rows.Close()
	out := []credentialMetadata{}
	for rows.Next() {
		var m credentialMetadata
		if err = rows.Scan(&m.ID, &m.ProjectID, &m.Scope, &m.CreatedAt, &m.ExpiresAt, &m.RevokedAt, &m.RotatedFrom); err != nil {
			problem(w, 503, "cannot list credentials")
			return
		}
		out = append(out, m)
	}
	if rows.Err() != nil {
		problem(w, 503, "cannot list credentials")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	respond(w, 200, out)
}

func (s *Server) revokeProjectCredential(w http.ResponseWriter, r *http.Request) {
	id := chi.URLParam(r, "credentialID")
	if _, err := uuid.Parse(id); err != nil {
		problem(w, 400, "invalid credential ID")
		return
	}
	tx, projectID, _, ok := s.credentialOwnerTx(w, r)
	if !ok {
		return
	}
	defer tx.Rollback(r.Context())
	var revoked time.Time
	err := tx.QueryRow(r.Context(), "UPDATE project_api_credentials SET revoked_at=coalesce(revoked_at,now()) WHERE id=$1 AND project_id=$2 RETURNING revoked_at", id, projectID).Scan(&revoked)
	if errors.Is(err, pgx.ErrNoRows) {
		problem(w, 404, "credential not found")
		return
	}
	if err != nil || tx.Commit(r.Context()) != nil {
		problem(w, 503, "cannot revoke credential")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	respond(w, 200, map[string]any{"id": id, "revoked_at": revoked})
}

func (s *Server) rotateProjectCredential(w http.ResponseWriter, r *http.Request) {
	id := chi.URLParam(r, "credentialID")
	if _, err := uuid.Parse(id); err != nil {
		problem(w, 400, "invalid credential ID")
		return
	}
	expires, ok := readCredentialExpiry(w, r)
	if !ok {
		return
	}
	tx, projectID, developer, ok := s.credentialOwnerTx(w, r)
	if !ok {
		return
	}
	defer tx.Rollback(r.Context())
	var revoked *time.Time
	err := tx.QueryRow(r.Context(), "SELECT revoked_at FROM project_api_credentials WHERE id=$1 AND project_id=$2 FOR UPDATE", id, projectID).Scan(&revoked)
	if errors.Is(err, pgx.ErrNoRows) {
		problem(w, 404, "credential not found")
		return
	}
	if err != nil {
		problem(w, 503, "cannot rotate credential")
		return
	}
	if revoked != nil {
		var replacement *string
		if err = tx.QueryRow(r.Context(), "SELECT id FROM project_api_credentials WHERE rotated_from=$1 AND project_id=$2", id, projectID).Scan(&replacement); err != nil && !errors.Is(err, pgx.ErrNoRows) {
			problem(w, 503, "cannot inspect rotation")
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		respond(w, 409, map[string]any{"error": "credential already revoked or rotated", "replacement_id": replacement, "secret_available": false})
		return
	}
	secret, digest, err := credentialSecret()
	if err != nil {
		problem(w, 503, "cannot rotate credential")
		return
	}
	newID := uuid.NewString()
	var created time.Time
	err = tx.QueryRow(r.Context(), "INSERT INTO project_api_credentials(id,project_id,credential_hash,created_by,expires_at,permission_scope,rotated_from) VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING created_at", newID, projectID, digest, developer, expires, projectCredentialScope, id).Scan(&created)
	if err == nil {
		_, err = tx.Exec(r.Context(), "UPDATE project_api_credentials SET revoked_at=now() WHERE id=$1 AND project_id=$2", id, projectID)
	}
	if err != nil || tx.Commit(r.Context()) != nil {
		problem(w, 503, "cannot rotate credential")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	respond(w, 201, map[string]any{"id": newID, "project_id": projectID, "scope": projectCredentialScope, "created_at": created, "expires_at": expires, "rotated_from": id, "credential": secret})
}

// A project key is a second capability on hosted agent calls. It is never a
// control-plane bearer or a replacement for the per-trial session token.
func (s *Server) projectCredentialForSession(w http.ResponseWriter, r *http.Request, trialID string) (string, bool) {
	if s.HostedAuth == nil {
		return "", true
	}
	secret := r.Header.Get("X-AgentProof-Project-Credential")
	digest, valid := credentialDigest(secret)
	if !valid {
		problem(w, 401, "project credential required")
		return "", false
	}
	var validKey bool
	err := s.Pool.QueryRow(r.Context(), "SELECT external_project_credential_valid($1,$2)", trialID, digest).Scan(&validKey)
	if err != nil {
		problem(w, 503, "cannot verify project credential")
		return "", false
	}
	if !validKey {
		problem(w, 401, "invalid project credential")
		return "", false
	}
	return digest, true
}

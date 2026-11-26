package server

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"golang.org/x/oauth2"
)

const sessionCookie = "agentproof_session"
const challengeCookie = "agentproof_login"

type BrowserAuth struct {
	OIDC                                        *OIDCVerifier
	ClientID, ClientSecret, APIAudience, Origin string
}

func browserSecret() (string, error) {
	var b [32]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b[:]), nil
}
func browserHash(value string) string {
	sum := sha256.Sum256([]byte(value))
	return hex.EncodeToString(sum[:])
}
func (b *BrowserAuth) secure() bool { return strings.HasPrefix(b.Origin, "https://") }
func (b *BrowserAuth) cookie(name, value string, age int) *http.Cookie {
	return &http.Cookie{Name: name, Value: value, Path: "/", MaxAge: age, HttpOnly: true, Secure: b.secure(), SameSite: http.SameSiteLaxMode}
}
func (b *BrowserAuth) config() *oauth2.Config {
	return b.OIDC.BrowserConfig(b.ClientID, b.ClientSecret, b.Origin+"/auth/callback")
}
func (s *Server) browserLogin(w http.ResponseWriter, r *http.Request) {
	b := s.BrowserAuth
	if b == nil {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	state, err := browserSecret()
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	browser, err := browserSecret()
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	nonce, err := browserSecret()
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	verifier := oauth2.GenerateVerifier()
	_, _ = s.Pool.Exec(r.Context(), `DELETE FROM hosted_login_challenges WHERE expires_at<now()`)
	_, err = s.Pool.Exec(r.Context(), `INSERT INTO hosted_login_challenges(state_hash,browser_hash,code_verifier,nonce,expires_at) VALUES($1,$2,$3,$4,now()+interval '5 minutes')`, browserHash(state), browserHash(browser), verifier, nonce)
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	http.SetCookie(w, b.cookie(challengeCookie, browser, 300))
	url := b.config().AuthCodeURL(state, oauth2.S256ChallengeOption(verifier), oauth2.SetAuthURLParam("nonce", nonce), oauth2.SetAuthURLParam("audience", b.APIAudience))
	http.Redirect(w, r, url, http.StatusFound)
}
func (s *Server) browserCallback(w http.ResponseWriter, r *http.Request) {
	b := s.BrowserAuth
	if b == nil {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	state, code := r.URL.Query().Get("state"), r.URL.Query().Get("code")
	if len(state) != 43 || code == "" || r.URL.Query().Get("error") != "" {
		problem(w, 400, "login failed")
		return
	}
	cookie, err := r.Cookie(challengeCookie)
	if err != nil || len(cookie.Value) != 43 {
		problem(w, 400, "login failed")
		return
	}
	// DELETE RETURNING consumes the challenge before exchanging the code.
	var verifier, nonce string
	var expires time.Time
	err = s.Pool.QueryRow(r.Context(), `DELETE FROM hosted_login_challenges WHERE state_hash=$1 AND browser_hash=$2 AND expires_at>now() RETURNING code_verifier,nonce,expires_at`, browserHash(state), browserHash(cookie.Value)).Scan(&verifier, &nonce, &expires)
	if err != nil || !expires.After(time.Now()) {
		problem(w, 400, "login failed")
		return
	}
	http.SetCookie(w, b.cookie(challengeCookie, "", -1))
	token, err := b.config().Exchange(r.Context(), code, oauth2.VerifierOption(verifier))
	if err != nil {
		problem(w, 401, "login failed")
		return
	}
	rawID, ok := token.Extra("id_token").(string)
	if !ok {
		problem(w, 401, "login failed")
		return
	}
	id, err := b.OIDC.VerifyIDToken(r.Context(), rawID, b.ClientID)
	if err != nil {
		problem(w, 401, "login failed")
		return
	}
	var claims struct {
		Nonce string `json:"nonce"`
	}
	if id.Claims(&claims) != nil || claims.Nonce != nonce {
		problem(w, 401, "login failed")
		return
	}
	principal, err := b.OIDC.Verify(r.Context(), token.AccessToken)
	if err != nil || principal.Subject != id.Subject || principal.Issuer != id.Issuer {
		problem(w, 401, "login failed")
		return
	}
	secret, err := browserSecret()
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	csrf, err := browserSecret()
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	expires = id.Expiry
	if token.Expiry.Before(expires) {
		expires = token.Expiry
	}
	if max := time.Now().Add(time.Hour); expires.After(max) {
		expires = max
	}
	if !expires.After(time.Now()) {
		problem(w, 401, "login failed")
		return
	}
	_, _ = s.Pool.Exec(r.Context(), `DELETE FROM hosted_browser_sessions WHERE expires_at<now()`)
	_, err = s.Pool.Exec(r.Context(), `INSERT INTO hosted_browser_sessions(session_hash,csrf_hash,issuer,subject,expires_at) VALUES($1,$2,$3,$4,$5)`, browserHash(secret), browserHash(csrf), principal.Issuer, principal.Subject, expires)
	if err != nil {
		problem(w, 503, "login unavailable")
		return
	}
	http.SetCookie(w, b.cookie(sessionCookie, secret, int(time.Until(expires).Seconds())))
	// The callback never puts an access or ID token in a URL or browser payload.
	http.Redirect(w, r, b.Origin+"/", http.StatusFound)
}
func (s *Server) browserSession(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Vary", "Cookie")
	p, csrf, err := s.lookupBrowserSession(r)
	if err != nil {
		if !errors.Is(err, ErrInvalidToken) {
			problem(w, 503, "session unavailable")
			return
		}
		problem(w, 401, "authentication required")
		return
	}
	respond(w, 200, map[string]string{"issuer": p.Issuer, "subject": p.Subject, "csrf_token": csrf})
}
func (s *Server) lookupBrowserSession(r *http.Request) (Principal, string, error) {
	c, err := r.Cookie(sessionCookie)
	if err != nil || len(c.Value) != 43 {
		return Principal{}, "", ErrInvalidToken
	}
	var p Principal
	var csrfHash string
	err = s.Pool.QueryRow(r.Context(), `SELECT issuer,subject,csrf_hash FROM hosted_browser_sessions WHERE session_hash=$1 AND expires_at>now()`, browserHash(c.Value)).Scan(&p.Issuer, &p.Subject, &csrfHash)
	if errors.Is(err, pgx.ErrNoRows) {
		return Principal{}, "", ErrInvalidToken
	}
	if err != nil {
		return Principal{}, "", err
	}
	return p, csrfHash, nil
}
func (s *Server) browserLogout(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	_, csrf, err := s.lookupBrowserSession(r)
	provided := r.Header.Get("X-AgentProof-CSRF")
	if err != nil || !s.browserMutationAllowed(r) || len(provided) != len(csrf) || subtle.ConstantTimeCompare([]byte(provided), []byte(csrf)) != 1 {
		problem(w, 403, "request origin rejected")
		return
	}
	if c, err := r.Cookie(sessionCookie); err == nil && len(c.Value) == 43 {
		if _, err = s.Pool.Exec(r.Context(), `DELETE FROM hosted_browser_sessions WHERE session_hash=$1`, browserHash(c.Value)); err != nil {
			problem(w, 503, "logout unavailable")
			return
		}
	}
	http.SetCookie(w, s.BrowserAuth.cookie(sessionCookie, "", -1))
	w.WriteHeader(204)
}
func (s *Server) browserMutationAllowed(r *http.Request) bool {
	if s.BrowserAuth == nil {
		return false
	}
	origin := r.Header.Get("Origin")
	if origin != s.BrowserAuth.Origin {
		return false
	}
	parsed, err := url.Parse(origin)
	return err == nil && parsed.Scheme != "" && parsed.Host != ""
}
func (s *Server) browserAuthentication(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Add("Vary", "Authorization")
		w.Header().Add("Vary", "Cookie")
		if header := r.Header.Get("Authorization"); header != "" {
			oidcAuthentication(s.HostedAuth)(next).ServeHTTP(w, r)
			return
		}
		p, csrfHash, err := s.lookupBrowserSession(r)
		if err != nil {
			if !errors.Is(err, ErrInvalidToken) {
				problem(w, 503, "session unavailable")
				return
			}
			problem(w, 401, "authentication required")
			return
		}
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			provided := r.Header.Get("X-AgentProof-CSRF")
			if !s.browserMutationAllowed(r) || len(provided) != len(csrfHash) || subtle.ConstantTimeCompare([]byte(provided), []byte(csrfHash)) != 1 {
				problem(w, 403, "request origin rejected")
				return
			}
		}
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), principalKey{}, p)))
	})
}

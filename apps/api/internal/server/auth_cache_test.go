package server

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestHostedIdentityResponsesCannotBeCached(t *testing.T) {
	for _, tc := range []struct {
		name, token string
		valid       bool
		status      int
	}{
		{"missing", "", false, 401},
		{"invalid", "rejected", false, 401},
		{"authorized", "accepted", true, 200},
		{"downstream_error", "accepted", true, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			verifier := tokenVerifier{"accepted": {Issuer: "https://issuer.test", Subject: "developer-a"}}
			calls := 0
			handler := oidcAuthentication(verifier)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				if p, ok := principalFrom(r.Context()); !ok || p.Subject != "developer-a" {
					t.Fatal("missing verified identity")
				}
				w.WriteHeader(tc.status)
			}))
			request := httptest.NewRequest(http.MethodGet, "/api/v2/projects", nil)
			if tc.token != "" {
				request.Header.Set("Authorization", "Bearer "+tc.token)
			}
			// Cookies alone cannot authorize the current API access-token boundary.
			request.AddCookie(&http.Cookie{Name: "session", Value: "unverified"})
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, request)
			if response.Code != tc.status {
				t.Fatalf("status %d", response.Code)
			}
			if (calls == 1) != tc.valid {
				t.Fatal("unauthorized handler execution")
			}
			if response.Header().Get("Cache-Control") != "no-store" || response.Header().Get("Vary") != "Authorization" {
				t.Fatal("identity response may be cached")
			}
		})
	}
}

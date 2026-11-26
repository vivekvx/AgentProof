package main

import (
	"strings"
	"testing"
)

func TestRunRejectsMissingControlTokenBeforeDatabaseAccess(t *testing.T) {
	t.Setenv("API_ADDRESS", "127.0.0.1:0")
	t.Setenv("AGENTPROOF_API_TOKEN", "")
	t.Setenv("DATABASE_URL", "postgresql://invalid:invalid@127.0.0.1:1/missing")
	err := run()
	if err == nil || !strings.Contains(err.Error(), "AGENTPROOF_API_TOKEN") {
		t.Fatalf("startup did not fail closed on missing control token: %v", err)
	}
}

func TestRunRejectsIncompleteOIDCConfigurationBeforeDatabaseAccess(t *testing.T) {
	t.Setenv("API_ADDRESS", "127.0.0.1:0")
	t.Setenv("AGENTPROOF_AUTH_MODE", "oidc")
	t.Setenv("AGENTPROOF_OIDC_ISSUER", "")
	t.Setenv("AGENTPROOF_OIDC_CLIENT_ID", "")
	t.Setenv("DATABASE_URL", "postgresql://invalid:invalid@127.0.0.1:1/missing")
	err := run()
	if err == nil || !strings.Contains(err.Error(), "OIDC mode requires") {
		t.Fatalf("OIDC startup did not fail closed: %v", err)
	}
}
func TestBrowserOIDCConfigurationFailsClosed(t *testing.T) {
	for _, tc := range []struct {
		origin, id, secret string
		allowed            bool
	}{
		{"", "", "", true},
		{"https://app.example.test", "client", "secret", true},
		{"http://127.0.0.1:5173", "client", "secret", true},
		{"http://app.example.test", "client", "secret", false},
		{"https://user:pass@app.example.test", "client", "secret", false},
		{"https://app.example.test/path", "client", "secret", false},
		{"https://app.example.test", "", "secret", false},
		{"https://app.example.test", "client", "", false},
	} {
		if (validateBrowserOIDC(tc.origin, tc.id, tc.secret) == nil) != tc.allowed {
			t.Fatalf("browser configuration acceptance mismatch for %q", tc.origin)
		}
	}
	for _, tc := range []struct {
		issuer  string
		allowed bool
	}{
		{"https://issuer.example.test/realm", true},
		{"http://localhost:8081", true},
		{"http://issuer.example.test", false},
		{"https://user:pass@issuer.example.test", false},
		{"https://issuer.example.test?token=value", false},
	} {
		if (validateOIDCIssuer(tc.issuer) == nil) != tc.allowed {
			t.Fatalf("issuer configuration acceptance mismatch for %q", tc.issuer)
		}
	}
}

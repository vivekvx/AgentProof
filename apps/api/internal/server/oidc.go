package server

import (
	"context"
	"github.com/coreos/go-oidc/v3/oidc"
	"github.com/go-jose/go-jose/v4"
	"golang.org/x/oauth2"
	"strings"
)

// OIDCVerifier verifies tokens through the issuer discovery document and JWKS.
// It is constructed only when hosted mode has complete configuration.
type OIDCVerifier struct {
	issuer   string
	verifier *oidc.IDTokenVerifier
	provider *oidc.Provider
}

func NewOIDCVerifier(ctx context.Context, issuer, clientID string) (*OIDCVerifier, error) {
	provider, err := oidc.NewProvider(ctx, issuer)
	if err != nil {
		return nil, err
	}
	return &OIDCVerifier{issuer: issuer, verifier: provider.Verifier(&oidc.Config{ClientID: clientID}), provider: provider}, nil
}
func (v *OIDCVerifier) BrowserConfig(clientID, clientSecret, redirectURL string) *oauth2.Config {
	return &oauth2.Config{ClientID: clientID, ClientSecret: clientSecret, RedirectURL: redirectURL, Endpoint: v.provider.Endpoint(), Scopes: []string{oidc.ScopeOpenID, "agentproof:api"}}
}
func (v *OIDCVerifier) VerifyIDToken(ctx context.Context, raw, clientID string) (*oidc.IDToken, error) {
	return v.provider.Verifier(&oidc.Config{ClientID: clientID}).Verify(ctx, raw)
}
func (v *OIDCVerifier) Verify(ctx context.Context, raw string) (Principal, error) {
	// RFC 9068 access tokens have an explicit type. Login ID tokens are not
	// API credentials, even when they happen to have the same audience.
	parsed, err := jose.ParseSigned(raw, []jose.SignatureAlgorithm{jose.RS256})
	if err != nil || len(parsed.Signatures) != 1 || parsed.Signatures[0].Header.ExtraHeaders[jose.HeaderType] != "at+jwt" {
		return Principal{}, ErrInvalidToken
	}
	token, err := v.verifier.Verify(ctx, raw)
	if err != nil {
		return Principal{}, ErrInvalidToken
	}
	var claims struct {
		Subject string `json:"sub"`
		Issuer  string `json:"iss"`
		Scope   string `json:"scope"`
	}
	if err = token.Claims(&claims); err != nil || claims.Subject == "" || claims.Issuer != v.issuer {
		return Principal{}, ErrInvalidToken
	}
	allowed := false
	for _, scope := range strings.Fields(claims.Scope) {
		if scope == "agentproof:api" {
			allowed = true
		}
	}
	if !allowed {
		return Principal{}, ErrInvalidToken
	}
	return Principal{Issuer: claims.Issuer, Subject: claims.Subject}, nil
}

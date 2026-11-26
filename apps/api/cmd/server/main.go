package main

import (
	"context"
	"errors"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/vivekvx/AgentProof/apps/api/internal/server"
	"github.com/vivekvx/AgentProof/db"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.temporal.io/sdk/client"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

func env(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}
func validateBrowserOIDC(origin, clientID, clientSecret string) error {
	if origin == "" && clientID == "" && clientSecret == "" {
		return nil
	}
	parsed, err := url.Parse(origin)
	if err != nil || parsed.String() != origin || parsed.Host == "" || parsed.User != nil || parsed.Path != "" || parsed.RawQuery != "" || parsed.Fragment != "" || clientID == "" || clientSecret == "" || (parsed.Scheme != "https" && !(parsed.Scheme == "http" && (parsed.Hostname() == "localhost" || parsed.Hostname() == "127.0.0.1"))) {
		return errors.New("browser OIDC requires a valid web origin and client credentials")
	}
	return nil
}
func validateOIDCIssuer(raw string) error {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Host == "" || parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" || (parsed.Scheme != "https" && !(parsed.Scheme == "http" && (parsed.Hostname() == "localhost" || parsed.Hostname() == "127.0.0.1"))) {
		return errors.New("OIDC issuer must use HTTPS outside loopback tests")
	}
	return nil
}
func run() error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	listenAddress := env("API_ADDRESS", "127.0.0.1:8080")
	apiToken := os.Getenv("AGENTPROOF_API_TOKEN")
	hostedMode := os.Getenv("AGENTPROOF_AUTH_MODE") == "oidc"
	if mode := os.Getenv("AGENTPROOF_AUTH_MODE"); mode != "" && mode != "local" && mode != "oidc" {
		return errors.New("unsupported authentication mode")
	}
	if !hostedMode {
		if err := server.ValidateListenSecurity(listenAddress, apiToken); err != nil {
			return err
		}
	} else if os.Getenv("AGENTPROOF_OIDC_ISSUER") == "" || os.Getenv("AGENTPROOF_OIDC_API_AUDIENCE") == "" {
		return errors.New("OIDC mode requires AGENTPROOF_OIDC_ISSUER and AGENTPROOF_OIDC_API_AUDIENCE")
	} else if len(os.Getenv("AGENTPROOF_HOSTED_SESSION_SIGNING_KEY")) < 32 {
		return errors.New("OIDC mode requires AGENTPROOF_HOSTED_SESSION_SIGNING_KEY with at least 32 characters")
	} else if strings.HasPrefix(os.Getenv("AGENTPROOF_HOSTED_SESSION_SIGNING_KEY"), "apc_v1_") {
		return errors.New("project credential cannot be configured as the hosted session signing key")
	} else if apiToken != "" && apiToken == os.Getenv("AGENTPROOF_HOSTED_SESSION_SIGNING_KEY") {
		return errors.New("hosted session signing key must differ from the local operator token")
	}
	if hostedMode {
		if err := validateOIDCIssuer(os.Getenv("AGENTPROOF_OIDC_ISSUER")); err != nil {
			return err
		}
		if err := validateBrowserOIDC(os.Getenv("AGENTPROOF_WEB_ORIGIN"), os.Getenv("AGENTPROOF_OIDC_WEB_CLIENT_ID"), os.Getenv("AGENTPROOF_OIDC_WEB_CLIENT_SECRET")); err != nil {
			return err
		}
	}
	options := []sdktrace.TracerProviderOption{sdktrace.WithResource(resource.NewWithAttributes("", attribute.String("service.name", "agentproof-api")))}
	if os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT") != "" {
		exporter, err := otlptracehttp.New(ctx)
		if err != nil {
			return err
		}
		options = append(options, sdktrace.WithBatcher(exporter))
	}
	provider := sdktrace.NewTracerProvider(options...)
	otel.SetTracerProvider(provider)
	defer provider.Shutdown(context.Background())
	otel.SetTextMapPropagator(propagation.TraceContext{})
	pool, err := pgxpool.New(ctx, os.Getenv("DATABASE_URL"))
	if err != nil {
		return err
	}
	defer pool.Close()
	if os.Getenv("AGENTPROOF_MIGRATIONS_EXTERNAL") != "1" {
		if err = db.Migrate(ctx, pool); err != nil {
			return err
		}
	}
	opts, err := server.TemporalOptions(env("TEMPORAL_ADDRESS", "localhost:7233"))
	if err != nil {
		return err
	}
	temporal, err := client.Dial(opts)
	if err != nil {
		return err
	}
	defer temporal.Close()
	api := &server.Server{Pool: pool, Starter: server.TemporalStarter{Client: temporal}, BearerToken: apiToken, RequireAuth: true}
	if hostedMode {
		api.HostedSessionSigningKey = os.Getenv("AGENTPROOF_HOSTED_SESSION_SIGNING_KEY")
		var unsafe bool
		if err := pool.QueryRow(ctx, `SELECT r.rolsuper OR r.rolbypassrls OR c.relowner=r.oid FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname=current_user AND c.oid='benchmark_evaluation_projects'::regclass`).Scan(&unsafe); err != nil || unsafe {
			return errors.New("hosted API requires a non-owner NOBYPASSRLS runtime role")
		}
		issuer, clientID := os.Getenv("AGENTPROOF_OIDC_ISSUER"), os.Getenv("AGENTPROOF_OIDC_API_AUDIENCE")
		verifier, verifyErr := server.NewOIDCVerifier(ctx, issuer, clientID)
		if verifyErr != nil {
			return verifyErr
		}
		api.HostedAuth = verifier
		origin := os.Getenv("AGENTPROOF_WEB_ORIGIN")
		webClientID := os.Getenv("AGENTPROOF_OIDC_WEB_CLIENT_ID")
		clientSecret := os.Getenv("AGENTPROOF_OIDC_WEB_CLIENT_SECRET")
		if origin != "" || webClientID != "" || clientSecret != "" {
			api.BrowserAuth = &server.BrowserAuth{OIDC: verifier, ClientID: webClientID, ClientSecret: clientSecret, APIAudience: clientID, Origin: origin}
		}
	}
	go api.Dispatch(ctx)
	go api.DispatchBenchmarks(ctx)
	if !hostedMode {
		go api.ExpireStudies(ctx)
	}
	httpServer := &http.Server{Addr: listenAddress, Handler: api.Routes(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 60 * time.Second}
	go func() {
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(shutdown)
	}()
	slog.Info("AgentProof API ready", "address", httpServer.Addr)
	err = httpServer.ListenAndServe()
	if err == http.ErrServerClosed {
		return nil
	}
	return err
}
func main() {
	if err := run(); err != nil {
		slog.Error("API stopped", "error", err)
		os.Exit(1)
	}
}

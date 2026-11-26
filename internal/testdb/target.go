// Package testdb guards test setup before it can migrate or write a database.
package testdb

import (
	"context"
	"errors"
	"fmt"
	"regexp"

	"github.com/jackc/pgx/v5"
)

var ordinaryName = regexp.MustCompile(`^agentproof_test(?:_[a-z0-9]+)*$`)
var freshName = regexp.MustCompile(`^agentproof_(?:[a-z0-9]+_)*test(?:_[a-z0-9]+)*$`)

// Validate checks the named and connected database before any test migration.
func Validate(ctx context.Context, dsn string) error {
	return validate(ctx, dsn, ordinaryName, false)
}

// ValidateFresh also requires an empty public schema for opt-in lifecycle tests.
func ValidateFresh(ctx context.Context, dsn string) error {
	return validate(ctx, dsn, freshName, true)
}

func validate(ctx context.Context, dsn string, name *regexp.Regexp, fresh bool) error {
	if dsn == "" {
		return errors.New("explicit test database URL required")
	}
	config, err := pgx.ParseConfig(dsn)
	if err != nil {
		return fmt.Errorf("invalid test database URL: %w", err)
	}
	if !name.MatchString(config.Database) {
		return errors.New("test URL must name a dedicated AgentProof test database")
	}
	conn, err := pgx.ConnectConfig(ctx, config)
	if err != nil {
		return fmt.Errorf("cannot verify test database: %w", err)
	}
	defer conn.Close(ctx)
	var actual string
	if err = conn.QueryRow(ctx, "SELECT current_database()").Scan(&actual); err != nil {
		return err
	}
	if actual != config.Database {
		return errors.New("connected database differs from test URL")
	}
	if fresh {
		var tables int
		if err = conn.QueryRow(ctx, "SELECT count(*) FROM pg_tables WHERE schemaname='public'").Scan(&tables); err != nil {
			return err
		}
		if tables != 0 {
			return errors.New("lifecycle test requires a fresh empty database")
		}
	}
	return nil
}

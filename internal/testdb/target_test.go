package testdb

import (
	"context"
	"strings"
	"testing"
)

func TestRejectsUnsafeTargetBeforeConnecting(t *testing.T) {
	for _, dsn := range []string{
		"",
		"not a connection string",
		"postgresql://agentproof:synthetic@127.0.0.1/agentproof",
		"postgresql://agentproof:synthetic@127.0.0.1/postgres",
		"postgresql://agentproof:synthetic@127.0.0.1/agentproof_backup_test",
	} {
		if err := Validate(context.Background(), dsn); err == nil {
			t.Fatalf("accepted unsafe target: %q", dsn)
		}
	}
	if err := ValidateFresh(context.Background(), "postgresql://agentproof:synthetic@127.0.0.1/agentproof"); err == nil {
		t.Fatal("accepted main database as a lifecycle target")
	}
	if !strings.HasPrefix(ordinaryName.String(), "^") || !freshName.MatchString("agentproof_r2a_test_123") {
		t.Fatal("test target patterns changed unexpectedly")
	}
}

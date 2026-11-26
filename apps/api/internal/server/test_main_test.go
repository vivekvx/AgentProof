package server

import (
	"context"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/vivekvx/AgentProof/internal/testdb"
)

func TestMain(m *testing.M) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if target := os.Getenv("TEST_DATABASE_URL"); target != "" {
		if err := testdb.Validate(ctx, target); err != nil {
			fmt.Fprintln(os.Stderr, "unsafe TEST_DATABASE_URL:", err)
			os.Exit(2)
		}
	}
	if target := os.Getenv("R2A_TEST_ADMIN_URL"); target != "" {
		if err := testdb.ValidateFresh(ctx, target); err != nil {
			fmt.Fprintln(os.Stderr, "unsafe R2A_TEST_ADMIN_URL:", err)
			os.Exit(2)
		}
	}
	os.Exit(m.Run())
}

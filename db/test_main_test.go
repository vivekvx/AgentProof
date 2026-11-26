package db

import (
	"context"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/vivekvx/AgentProof/internal/testdb"
)

func TestMain(m *testing.M) {
	if target := os.Getenv("TEST_DATABASE_URL"); target != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := testdb.Validate(ctx, target); err != nil {
			fmt.Fprintln(os.Stderr, "unsafe TEST_DATABASE_URL:", err)
			os.Exit(2)
		}
	}
	os.Exit(m.Run())
}

package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/jackc/pgx/v5"
)

type boundedOutput struct {
	bytes.Buffer
	limit int
}

func (b *boundedOutput) Write(p []byte) (int, error) {
	if b.Len()+len(p) > b.limit {
		return 0, errors.New("export exceeds response limit")
	}
	return b.Buffer.Write(p)
}
func exportSourceRoot() (string, error) {
	dir, err := os.Getwd()
	if err != nil {
		return "", err
	}
	for i := 0; i < 6; i++ {
		if _, err := os.Stat(filepath.Join(dir, "engine", "pyproject.toml")); err == nil {
			return dir, nil
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	return "", errors.New("export source unavailable")
}

// The existing Python exporter remains the sole implementation of bundle
// provenance and aggregate formulas. The API only authorizes the object and
// streams its already versioned JSON result.
func (s *Server) exportBundle(w http.ResponseWriter, r *http.Request) {
	id, ok := validUUID(w, r)
	if !ok {
		return
	}
	kind := "trial"
	evaluationID := id
	if chi.URLParam(r, "kind") == "evaluations" {
		kind = "evaluation"
	} else {
		err := s.Pool.QueryRow(r.Context(), `SELECT evaluation_id FROM benchmark_trials WHERE id=$1`, id).Scan(&evaluationID)
		if errors.Is(err, pgx.ErrNoRows) {
			problem(w, 404, "trial not found")
			return
		}
		if err != nil {
			problem(w, 503, "cannot read trial")
			return
		}
	}
	if _, _, ok = s.hostedEvaluationAccess(w, r, evaluationID, false); !ok {
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
	defer cancel()
	root, err := exportSourceRoot()
	if err != nil {
		problem(w, 503, "verified export unavailable")
		return
	}
	cmd := exec.CommandContext(ctx, "uv", "run", "--project", "engine", "--frozen", "--no-dev", "python", "-m", "agentproof.bundle", "export-stdout", kind, id)
	cmd.Dir = root
	cmd.Env = append(os.Environ(), "DATABASE_URL="+s.Pool.Config().ConnConfig.ConnString())
	output := &boundedOutput{limit: 256_000_000}
	cmd.Stdout = output
	// Export diagnostics may contain source paths or data; never send them to
	// the client, access log, or a browser error payload.
	cmd.Stderr = &boundedOutput{limit: 4096}
	if err := cmd.Run(); err != nil || ctx.Err() != nil || !bytes.HasPrefix(output.Bytes(), []byte(`{"`)) {
		problem(w, 503, "verified export unavailable")
		return
	}
	// Membership may have changed while the source bundle was assembled.
	if _, _, ok = s.hostedEvaluationAccess(w, r, evaluationID, false); !ok {
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="agentproof-%s-%s.json"`, kind, id))
	w.WriteHeader(200)
	_, _ = w.Write(bytes.TrimSpace(output.Bytes()))
}

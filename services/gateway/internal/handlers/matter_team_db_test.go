package handlers

// The ways a request could get around "a matter's documents are visible only to
// its team", against a real Postgres. Skipped unless GATEWAY_TEST_DATABASE_URL
// points at a throwaway database (see repository/matter_members_db_test.go).

import (
	"context"
	"net/http"
	"os"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"github.com/wakiliai/gateway/internal/auth"
	"github.com/wakiliai/gateway/internal/config"
	"github.com/wakiliai/gateway/internal/db"
	"github.com/wakiliai/gateway/internal/repository"
	"github.com/wakiliai/gateway/internal/storage"
)

func TestMatterTeamCannotBeBypassedDB(t *testing.T) {
	url := os.Getenv("GATEWAY_TEST_DATABASE_URL")
	if url == "" {
		t.Skip("GATEWAY_TEST_DATABASE_URL not set")
	}
	ctx := context.Background()
	database, err := db.Connect(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(database.Pool.Close)
	tenant := &repository.Tenant{ID: uuid.NewString(), Slug: "gwtest", Status: "active"}
	tenant.SchemaName = "tenant_" + strings.ReplaceAll(tenant.ID, "-", "")
	quoted := pgx.Identifier{tenant.SchemaName}.Sanitize()
	if _, err := database.Pool.Exec(ctx, "CREATE SCHEMA "+quoted); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _, _ = database.Pool.Exec(ctx, "DROP SCHEMA "+quoted+" CASCADE") })
	if _, err := database.ApplyTenant(ctx, "../../../../infra/migrations", tenant.SchemaName); err != nil {
		t.Fatal(err)
	}

	s := testServer()
	s.DB = database
	if s.Store, err = storage.New(&config.Config{S3Endpoint: "localhost:9", S3AccessKey: "k",
		S3SecretKey: "s", S3Region: "auto", S3Bucket: "test-bucket"}); err != nil {
		t.Fatal(err)
	}

	inTx := func(fn func(tx pgx.Tx) error) {
		t.Helper()
		if err := database.WithTenant(ctx, tenant.ID, tenant.SchemaName, fn); err != nil {
			t.Fatal(err)
		}
	}
	lead, outsider, colleague := uuid.NewString(), uuid.NewString(), uuid.NewString()
	file, doc := uuid.NewString(), uuid.NewString()
	inTx(func(tx pgx.Tx) error {
		for _, u := range []string{lead, outsider, colleague} {
			if _, err := tx.Exec(ctx, `INSERT INTO users (id, email, full_name, role, status, password_hash)
				VALUES ($1::uuid, $1::text || '@t.test', 'x', 'Associate', 'active', 'x')`, u); err != nil {
				return err
			}
		}
		if _, err := tx.Exec(ctx, `INSERT INTO files (id, reference, title, created_by, assigned_to)
			VALUES ($1, 'T-1', 'Matter', $2, $2)`, file, lead); err != nil {
			return err
		}
		if err := repository.EnsureMatterMember(ctx, tx, file, lead, "lead", lead); err != nil {
			return err
		}
		_, err := tx.Exec(ctx, `INSERT INTO archives (id, file_id, filename, object_key, doc_kind, uploaded_by)
			VALUES ($1, $2, 'm.txt', 'k1', 'other', $3)`, doc, file, lead)
		return err
	})
	as := func(user string) *auth.Claims { return &auth.Claims{UserID: user, Role: "Associate"} }
	onTeam := func(user string) bool {
		t.Helper()
		found := false
		inTx(func(tx pgx.Tx) error {
			members, err := repository.ListMatterMembers(ctx, tx, file)
			for _, m := range members {
				found = found || m.UserID == user
			}
			return err
		})
		return found
	}
	save := func(by, assignee string) int {
		body := `{"reference":"T-1","title":"Matter","status":"active","assigned_to":"` + assignee + `"}`
		return call("PUT", "/files/:id", "/files/"+file, body, s.UpdateFile, tenant, as(by)).Code
	}

	if code := save(outsider, outsider); code != http.StatusForbidden || onTeam(outsider) {
		t.Errorf("assigning yourself to a matter you are not on: code %d, on team %v", code, onTeam(outsider))
	}
	if code := save(outsider, lead); code != http.StatusOK {
		t.Errorf("an edit that keeps the assignment: code %d, want 200", code)
	}
	if code := save(lead, colleague); code != http.StatusOK || !onTeam(colleague) {
		t.Errorf("lead assigning a colleague: code %d, on team %v", code, onTeam(colleague))
	}
	inTx(func(tx pgx.Tx) error {
		_, err := repository.RevokeMatterMember(ctx, tx, file, colleague)
		return err
	})
	if code := save(lead, colleague); code != http.StatusOK || onTeam(colleague) {
		t.Errorf("saving an unchanged assignment restored a removed member (code %d)", code)
	}

	// No existence oracle: a hidden document and a missing one answer alike.
	for _, id := range []string{doc, uuid.NewString()} {
		if w := call("GET", "/archives/:id/download", "/archives/"+id+"/download", "", s.DownloadArchive, tenant, as(outsider)); w.Code != http.StatusForbidden {
			t.Errorf("downloading %s as an outsider: code %d, want 403", id, w.Code)
		}
	}

	replace := `{"filename":"new.txt","replaces_id":"` + doc + `"}`
	if w := call("POST", "/p", "/p", replace, s.PresignUpload, tenant, as(outsider)); w.Code != http.StatusForbidden {
		t.Errorf("replacing a document you cannot see: code %d, want 403", w.Code)
	}
	if w := call("POST", "/archives/:id/ingest", "/archives/"+doc+"/ingest", "", s.IngestDocument, tenant, as(outsider)); w.Code != http.StatusForbidden {
		t.Errorf("re-ingesting a document you cannot see: code %d, want 403", w.Code)
	}
	if w := call("POST", "/p", "/p", replace, s.PresignUpload, tenant, as(lead)); w.Code != http.StatusCreated {
		t.Errorf("lead replacing the document: code %d, want 201 (%s)", w.Code, w.Body)
	}

	// 0026 puts the opener of an existing matter on its team, but does not
	// restore someone who was removed.
	sql, err := os.ReadFile("../../../../infra/migrations/tenant/0026_matter_team_creators.sql")
	if err != nil {
		t.Fatal(err)
	}
	inTx(func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "INSERT INTO files (id, reference, title, created_by) VALUES ($1, 'T-2', 'Old', $2)",
			uuid.NewString(), colleague); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, "UPDATE matter_members SET revoked_at = now() WHERE file_id = $1 AND user_id = $2", file, lead); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, string(sql)); err != nil {
			return err
		}
		var active int
		if err := tx.QueryRow(ctx, "SELECT count(*) FROM matter_members WHERE revoked_at IS NULL").Scan(&active); err != nil {
			return err
		}
		if active != 1 {
			t.Errorf("active members after backfill = %d, want only the old matter's opener", active)
		}
		return nil
	})
}

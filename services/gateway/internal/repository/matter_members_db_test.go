package repository

// Matter-team document visibility against a real Postgres. Skipped unless
// GATEWAY_TEST_DATABASE_URL points at a throwaway database whose role may create
// schemas (e.g. the pgvector/pgvector:pg16 container with public migrations applied).

import (
	"context"
	"os"
	"path/filepath"
	"sort"
	"testing"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

func TestMatterTeamVisibilityDB(t *testing.T) {
	url := os.Getenv("GATEWAY_TEST_DATABASE_URL")
	if url == "" {
		t.Skip("GATEWAY_TEST_DATABASE_URL not set")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)

	schema := "tenant_gwtest_" + uuid.NewString()[:8]
	if _, err := conn.Exec(ctx, `CREATE SCHEMA "`+schema+`"`); err != nil {
		t.Fatal(err)
	}
	defer conn.Exec(ctx, `DROP SCHEMA "`+schema+`" CASCADE`) //nolint:errcheck
	files, _ := filepath.Glob("../../../../infra/migrations/tenant/*.sql")
	sort.Strings(files)
	if len(files) == 0 {
		t.Fatal("no tenant migrations found")
	}
	for _, f := range files {
		sql, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		tx, _ := conn.Begin(ctx)
		if _, err := tx.Exec(ctx, `SET LOCAL search_path = "`+schema+`", public`); err != nil {
			t.Fatal(err)
		}
		if _, err := tx.Exec(ctx, string(sql)); err != nil {
			t.Fatalf("%s: %v", f, err)
		}
		if err := tx.Commit(ctx); err != nil {
			t.Fatal(err)
		}
	}

	tx, err := conn.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx) //nolint:errcheck
	if _, err := tx.Exec(ctx, `SET LOCAL search_path = "`+schema+`", public`); err != nil {
		t.Fatal(err)
	}
	must := func(sql string, args ...any) {
		t.Helper()
		if _, err := tx.Exec(ctx, sql, args...); err != nil {
			t.Fatalf("%s: %v", sql, err)
		}
	}
	uploader, lead, member, outsider, partner := uuid.NewString(), uuid.NewString(), uuid.NewString(), uuid.NewString(), uuid.NewString()
	for _, u := range []string{uploader, lead, member, outsider, partner} {
		must(`INSERT INTO users (id, email, full_name, role, status, password_hash)
		      VALUES ($1::uuid, $1::text || '@t.test', 'x', 'associate', 'active', 'x')`, u)
	}
	file := uuid.NewString()
	must(`INSERT INTO files (id, reference, title, created_by) VALUES ($1, 'T-1', 'Matter', $2)`, file, uploader)
	if err := EnsureMatterMember(ctx, tx, file, lead, "lead", partner); err != nil {
		t.Fatal(err)
	}
	if err := EnsureMatterMember(ctx, tx, file, member, "member", lead); err != nil {
		t.Fatal(err)
	}
	// Re-adding the lead as a member must not downgrade them.
	if err := EnsureMatterMember(ctx, tx, file, lead, "member", partner); err != nil {
		t.Fatal(err)
	}
	if ok, _ := IsMatterLead(ctx, tx, file, lead); !ok {
		t.Fatal("lead was downgraded")
	}

	onMatter, firmWide := uuid.NewString(), uuid.NewString()
	must(`INSERT INTO archives (id, file_id, filename, object_key, doc_kind, uploaded_by)
	      VALUES ($1, $2, 'm.txt', 'k1', 'other', $3)`, onMatter, file, uploader)
	must(`INSERT INTO archives (id, filename, object_key, doc_kind, uploaded_by)
	      VALUES ($1, 'p.txt', 'k2', 'other', $2)`, firmWide, uploader)
	draft := uuid.NewString()
	must(`INSERT INTO drafts (id, file_id, doc_type, title, content, citations, created_by)
	      VALUES ($1, $2, 'letter', 'D', 'c', $3::jsonb, $4)`, draft, file,
		`[{"source_type":"SOURCE_TYPE_TENANT_PRIVATE","source_id":"`+onMatter+`"}]`, lead)

	// visible returns the documents the user sees, and whether they see the draft.
	visible := func(user string, senior bool) (map[string]bool, bool) {
		t.Helper()
		docs, err := ListArchives(ctx, tx, "", user, senior)
		if err != nil {
			t.Fatal(err)
		}
		out := map[string]bool{}
		for _, d := range docs {
			out[d.ID] = true
		}
		can, err := CanAccessArchive(ctx, tx, onMatter, user, senior)
		if err != nil {
			t.Fatal(err)
		}
		if can != out[onMatter] {
			t.Fatalf("CanAccessArchive (%v) disagrees with ListArchives for %s", can, user)
		}
		drafts, err := ListDrafts(ctx, tx, "", user, senior)
		if err != nil {
			t.Fatal(err)
		}
		return out, len(drafts) == 1
	}

	cases := []struct {
		name     string
		user     string
		senior   bool
		onMatter bool
		draft    bool // a draft on the matter: its author, the team, the Managing Partner
	}{
		{"uploader (not on the team)", uploader, false, true, false},
		{"lead (draft author)", lead, false, true, true},
		{"member", member, false, true, true},
		{"not on the team", outsider, false, false, false},
		{"managing partner", partner, true, true, true},
	}
	for _, c := range cases {
		got, draftSeen := visible(c.user, c.senior)
		if draftSeen != c.draft {
			t.Errorf("%s: draft visible=%v, want %v", c.name, draftSeen, c.draft)
		}
		if got[onMatter] != c.onMatter {
			t.Errorf("%s: matter document visible=%v, want %v", c.name, got[onMatter], c.onMatter)
		}
		if !got[firmWide] {
			t.Errorf("%s: a document on no matter must be firm-wide", c.name)
		}
	}

	// Removing someone hides the matter's documents from them again.
	if removed, err := RevokeMatterMember(ctx, tx, file, member); err != nil || !removed {
		t.Fatalf("revoke: %v %v", removed, err)
	}
	if got, draftSeen := visible(member, false); got[onMatter] || draftSeen {
		t.Error("removed member still sees the matter's document or draft")
	}
	if members, _ := ListMatterMembers(ctx, tx, file); len(members) != 1 || members[0].UserID != lead {
		t.Errorf("team after removal = %+v, want only the lead", members)
	}
	// A share still grants one document to someone off the team.
	must(`INSERT INTO archive_shares (archive_id, user_id) VALUES ($1, $2)`, onMatter, outsider)
	if got, draftSeen := visible(outsider, false); !got[onMatter] || draftSeen {
		t.Error("a share should grant that document, and only that document (not the team's draft)")
	}
}

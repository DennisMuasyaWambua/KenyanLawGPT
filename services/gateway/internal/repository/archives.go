package repository

import (
	"context"
	"errors"
	"encoding/json"
	"time"

	"github.com/jackc/pgx/v5"
)

type Archive struct {
	ID           string    `json:"id"`
	FileID     *string   `json:"file_id"`
	Filename     string    `json:"filename"`
	ObjectKey    string    `json:"object_key"`
	MimeType     string    `json:"mime_type"`
	SizeBytes    int64     `json:"size_bytes"`
	DocKind      string    `json:"doc_kind"` // contract|pleading|correspondence|evidence|precedent_note|other
	UploadedBy   string    `json:"uploaded_by"`
	IngestStatus string    `json:"ingest_status"` // pending|ingesting|ingested|failed
	CreatedAt    time.Time `json:"created_at"`
	Version      int       `json:"version"`
	Superseded   bool      `json:"superseded"`
	PreviousID   *string   `json:"previous_id,omitempty"`
	Restricted   bool      `json:"restricted"`
}

const docCols = "id, file_id, filename, object_key, mime_type, size_bytes, doc_kind, uploaded_by, ingest_status, created_at, version, superseded, previous_id, restricted"

func scanArchive(row pgx.Row) (*Archive, error) {
	var d Archive
	if err := row.Scan(&d.ID, &d.FileID, &d.Filename, &d.ObjectKey, &d.MimeType, &d.SizeBytes,
		&d.DocKind, &d.UploadedBy, &d.IngestStatus, &d.CreatedAt, &d.Version, &d.Superseded, &d.PreviousID, &d.Restricted); err != nil {
		return nil, err
	}
	return &d, nil
}

// archiveColsP returns docCols prefixed (for the version-chain CTE join).
func archiveColsP(p string) string {
	return p + "id, " + p + "file_id, " + p + "filename, " + p + "object_key, " + p + "mime_type, " +
		p + "size_bytes, " + p + "doc_kind, " + p + "uploaded_by, " + p + "ingest_status, " + p + "created_at, " +
		p + "version, " + p + "superseded, " + p + "previous_id, " + p + "restricted"
}

func InsertArchive(ctx context.Context, tx pgx.Tx, d *Archive) error {
	if d.Version == 0 {
		d.Version = 1
	}
	_, err := tx.Exec(ctx,
		`INSERT INTO archives (id, file_id, filename, object_key, mime_type, size_bytes, doc_kind, uploaded_by, ingest_status, version, previous_id)
		 VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)`,
		d.ID, d.FileID, d.Filename, d.ObjectKey, d.MimeType, d.SizeBytes, d.DocKind, d.UploadedBy, d.IngestStatus, d.Version, d.PreviousID)
	return err
}

func ArchiveByID(ctx context.Context, tx pgx.Tx, id string) (*Archive, error) {
	return scanArchive(tx.QueryRow(ctx, "SELECT "+docCols+" FROM archives WHERE id=$1", id))
}

// ListArchives returns current (non-superseded) documents the caller may see
// (see DocVisibleSQL: restriction, matter team, shares, Managing Partner).
func ListArchives(ctx context.Context, tx pgx.Tx, fileID, userID string, senior bool) ([]Archive, error) {
	q := "SELECT " + docCols + ` FROM archives WHERE superseded = false
		AND ` + DocVisibleSQL("archives", "$1::uuid", "$2::boolean")
	args := []any{userID, senior}
	if fileID != "" {
		q += " AND file_id = $3"
		args = append(args, fileID)
	}
	q += " ORDER BY created_at DESC LIMIT 200"
	rows, err := tx.Query(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Archive
	for rows.Next() {
		d, err := scanArchive(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, *d)
	}
	return out, rows.Err()
}

// ListArchiveVersions returns the version chain of a document (current + older),
// newest first, by walking previous_id backward.
func ListArchiveVersions(ctx context.Context, tx pgx.Tx, id string) ([]Archive, error) {
	q := `WITH RECURSIVE chain AS (
		SELECT ` + docCols + ` FROM archives WHERE id = $1
		UNION ALL
		SELECT ` + archiveColsP("a.") + ` FROM archives a JOIN chain c ON a.id = c.previous_id
	) SELECT ` + docCols + ` FROM chain ORDER BY version DESC`
	rows, err := tx.Query(ctx, q, id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Archive
	for rows.Next() {
		d, err := scanArchive(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, *d)
	}
	return out, rows.Err()
}

// MarkSuperseded flags an old version as replaced (hidden from current lists).
func MarkSuperseded(ctx context.Context, tx pgx.Tx, id string) error {
	_, err := tx.Exec(ctx, "UPDATE archives SET superseded = true WHERE id = $1", id)
	return err
}

// CanAccessArchive reports whether the caller may view/download the document.
// A document that does not exist gets the same "no" as one they may not see, so
// the answer does not reveal which ids exist.
func CanAccessArchive(ctx context.Context, tx pgx.Tx, archiveID, userID string, senior bool) (bool, error) {
	var ok bool
	err := tx.QueryRow(ctx,
		`SELECT `+DocVisibleSQL("a", "$2::uuid", "$3::boolean")+`
		 FROM archives a WHERE a.id = $1`, archiveID, userID, senior).Scan(&ok)
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	return ok, err
}

// --- sharing ---

func SetArchiveRestricted(ctx context.Context, tx pgx.Tx, id string, restricted bool) error {
	_, err := tx.Exec(ctx, "UPDATE archives SET restricted = $2 WHERE id = $1", id, restricted)
	return err
}

func ListArchiveShareUserIDs(ctx context.Context, tx pgx.Tx, archiveID string) ([]string, error) {
	rows, err := tx.Query(ctx, "SELECT user_id FROM archive_shares WHERE archive_id = $1", archiveID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		out = append(out, id)
	}
	return out, rows.Err()
}

// ReplaceArchiveShares sets the exact share list for a document.
func ReplaceArchiveShares(ctx context.Context, tx pgx.Tx, archiveID string, userIDs []string) error {
	if _, err := tx.Exec(ctx, "DELETE FROM archive_shares WHERE archive_id = $1", archiveID); err != nil {
		return err
	}
	for _, uid := range userIDs {
		if _, err := tx.Exec(ctx,
			"INSERT INTO archive_shares (archive_id, user_id) VALUES ($1,$2) ON CONFLICT DO NOTHING", archiveID, uid); err != nil {
			return err
		}
	}
	return nil
}

func SetIngestStatus(ctx context.Context, tx pgx.Tx, id, status string) error {
	_, err := tx.Exec(ctx, "UPDATE archives SET ingest_status=$2 WHERE id=$1", id, status)
	return err
}

func ArchiveIDsForSubject(ctx context.Context, tx pgx.Tx, subjectType, subjectID string) ([]string, []string, error) {
	// Archives linked (via files) to a client subject; used by KDPA erasure.
	var q string
	switch subjectType {
	case "client":
		q = `SELECT d.id, d.object_key FROM archives d JOIN files m ON m.id = d.file_id WHERE m.client_id = $1`
	case "user":
		q = `SELECT d.id, d.object_key FROM archives d WHERE d.uploaded_by = $1`
	default:
		return nil, nil, pgx.ErrNoRows
	}
	rows, err := tx.Query(ctx, q, subjectID)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()
	var ids, keys []string
	for rows.Next() {
		var id, key string
		if err := rows.Scan(&id, &key); err != nil {
			return nil, nil, err
		}
		ids = append(ids, id)
		keys = append(keys, key)
	}
	return ids, keys, rows.Err()
}

type Draft struct {
	ID        string          `json:"id"`
	FileID    *string         `json:"file_id"`
	DocType   string          `json:"doc_type"`
	Title     string          `json:"title"`
	Content   string          `json:"content"`
	Citations json.RawMessage `json:"citations"` // provenance objects, in [n] order
	Warnings  json.RawMessage `json:"warnings"`
	CreatedBy string          `json:"created_by"`
	CreatedAt time.Time       `json:"created_at"`
	UpdatedAt *time.Time      `json:"updated_at"`
}

func InsertDraft(ctx context.Context, tx pgx.Tx, d *Draft) error {
	_, err := tx.Exec(ctx,
		"INSERT INTO drafts (id, file_id, doc_type, title, content, citations, warnings, created_by) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
		d.ID, d.FileID, d.DocType, d.Title, d.Content, d.Citations, d.Warnings, d.CreatedBy)
	return err
}

// draftVisible limits drafts to those the caller could have made: a draft on a
// matter only for its team, and only when every firm document it cites is one
// the caller may see (a draft can repeat what is in its sources). $1 is the
// caller's user id, $2 whether they are senior (Managing Partner).
var draftVisible = `(d.created_by = $1::uuid OR $2::boolean OR (
	(d.file_id IS NULL OR EXISTS (SELECT 1 FROM matter_members mm WHERE mm.file_id = d.file_id
	                               AND mm.user_id = $1::uuid AND mm.revoked_at IS NULL))
	AND NOT EXISTS (
	SELECT 1 FROM jsonb_array_elements(d.citations) c
	JOIN archives a ON a.id::text = c->>'source_id'
	WHERE c->>'source_type' = 'SOURCE_TYPE_TENANT_PRIVATE'
	  AND NOT ` + DocVisibleSQL("a", "$1::uuid", "$2::boolean") + `)))`

func ListDrafts(ctx context.Context, tx pgx.Tx, fileID, userID string, senior bool) ([]Draft, error) {
	q := `SELECT d.id, d.file_id, d.doc_type, d.title, d.content, d.citations, d.warnings,
		d.created_by, d.created_at, d.updated_at FROM drafts d WHERE ` + draftVisible
	args := []any{userID, senior}
	if fileID != "" {
		q += " AND d.file_id = $3"
		args = append(args, fileID)
	}
	q += " ORDER BY d.created_at DESC LIMIT 100"
	rows, err := tx.Query(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Draft{}
	for rows.Next() {
		var d Draft
		if err := rows.Scan(&d.ID, &d.FileID, &d.DocType, &d.Title, &d.Content, &d.Citations,
			&d.Warnings, &d.CreatedBy, &d.CreatedAt, &d.UpdatedAt); err != nil {
			return nil, err
		}
		out = append(out, d)
	}
	return out, rows.Err()
}

// UpdateDraft saves an edit. It reports false when there is no such draft or
// the caller may not see it.
func UpdateDraft(ctx context.Context, tx pgx.Tx, id, title, content, userID string, senior bool) (bool, error) {
	tag, err := tx.Exec(ctx,
		`UPDATE drafts d SET title = COALESCE(NULLIF($4, ''), d.title), content = $5, updated_at = now()
		 WHERE d.id = $3 AND `+draftVisible,
		userID, senior, id, title, content)
	if err != nil {
		return false, err
	}
	return tag.RowsAffected() == 1, nil
}

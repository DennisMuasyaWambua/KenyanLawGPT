package repository

import (
	"context"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
)

// DocVisibleSQL is the single rule for which firm documents a person may see.
// The AI service applies the same rule (services/ai/app/db.py _visible_sql), so
// what the document list shows and what research may use never differ.
//
//   - a restricted document: only its uploader, people it is shared with, and
//     the Managing Partner;
//   - a document on a matter: only that matter's team (active matter_members),
//     plus its uploader, people it is shared with, and the Managing Partner;
//   - a document on no matter (precedents, templates): the whole firm.
//
// a is the archives alias; user and senior are SQL placeholders ("$1", "$2").
func DocVisibleSQL(a, user, senior string) string {
	return fmt.Sprintf(`(%[2]s OR %[1]s.uploaded_by = %[3]s
		OR EXISTS (SELECT 1 FROM archive_shares s WHERE s.archive_id = %[1]s.id AND s.user_id = %[3]s)
		OR (%[1]s.restricted = false AND (%[1]s.file_id IS NULL OR EXISTS (
			SELECT 1 FROM matter_members mm WHERE mm.file_id = %[1]s.file_id
			   AND mm.user_id = %[3]s AND mm.revoked_at IS NULL))))`, a, senior, user)
}

type MatterMember struct {
	UserID    string    `json:"user_id"`
	FullName  string    `json:"full_name"`
	Email     string    `json:"email"`
	Access    string    `json:"access"` // lead | member | read_only
	GrantedAt time.Time `json:"granted_at"`
}

// EnsureMatterMember adds someone to a matter's team, or restores them if they
// were removed. An existing lead is never downgraded by this call.
func EnsureMatterMember(ctx context.Context, tx pgx.Tx, fileID, userID, access, grantedBy string) error {
	_, err := tx.Exec(ctx,
		`INSERT INTO matter_members (file_id, user_id, access, granted_by)
		 VALUES ($1, $2, $3, NULLIF($4, '')::uuid)
		 ON CONFLICT (file_id, user_id) DO UPDATE SET
		   access = CASE WHEN matter_members.revoked_at IS NULL AND matter_members.access = 'lead'
		                 THEN 'lead' ELSE EXCLUDED.access END,
		   revoked_at = NULL, granted_by = EXCLUDED.granted_by, granted_at = now()`,
		fileID, userID, access, grantedBy)
	return err
}

// SetMatterMemberAccess sets a member's access exactly (used by the team editor).
func SetMatterMemberAccess(ctx context.Context, tx pgx.Tx, fileID, userID, access, grantedBy string) error {
	_, err := tx.Exec(ctx,
		`INSERT INTO matter_members (file_id, user_id, access, granted_by)
		 VALUES ($1, $2, $3, NULLIF($4, '')::uuid)
		 ON CONFLICT (file_id, user_id) DO UPDATE SET access = EXCLUDED.access,
		   revoked_at = NULL, granted_by = EXCLUDED.granted_by, granted_at = now()`,
		fileID, userID, access, grantedBy)
	return err
}

// RevokeMatterMember removes someone from the team; the row stays for the audit trail.
func RevokeMatterMember(ctx context.Context, tx pgx.Tx, fileID, userID string) (bool, error) {
	tag, err := tx.Exec(ctx,
		`UPDATE matter_members SET revoked_at = now()
		 WHERE file_id = $1 AND user_id = $2 AND revoked_at IS NULL`, fileID, userID)
	if err != nil {
		return false, err
	}
	return tag.RowsAffected() == 1, nil
}

func ListMatterMembers(ctx context.Context, tx pgx.Tx, fileID string) ([]MatterMember, error) {
	rows, err := tx.Query(ctx,
		`SELECT mm.user_id, u.full_name, u.email, mm.access, mm.granted_at
		   FROM matter_members mm JOIN users u ON u.id = mm.user_id
		  WHERE mm.file_id = $1 AND mm.revoked_at IS NULL
		  ORDER BY (mm.access = 'lead') DESC, u.full_name`, fileID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []MatterMember{}
	for rows.Next() {
		var m MatterMember
		if err := rows.Scan(&m.UserID, &m.FullName, &m.Email, &m.Access, &m.GrantedAt); err != nil {
			return nil, err
		}
		out = append(out, m)
	}
	return out, rows.Err()
}

// IsMatterLead reports whether the user leads the matter (may edit its team).
func IsMatterLead(ctx context.Context, tx pgx.Tx, fileID, userID string) (bool, error) {
	var ok bool
	err := tx.QueryRow(ctx,
		`SELECT EXISTS (SELECT 1 FROM matter_members WHERE file_id = $1 AND user_id = $2
		                 AND access = 'lead' AND revoked_at IS NULL)`, fileID, userID).Scan(&ok)
	return ok, err
}

-- Matter documents are visible only to the matter's team. 0025 put each assigned
-- advocate on it; add whoever opened the matter, as CreateFile does for new ones,
-- so they do not lose sight of its documents. Anyone already on the team, or
-- removed from it, is left as they are.
INSERT INTO matter_members (file_id, user_id, access, granted_by)
SELECT f.id, f.created_by, 'member', f.created_by
  FROM files f JOIN users u ON u.id = f.created_by
ON CONFLICT DO NOTHING;

package handlers

import (
	"net/http"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"github.com/wakiliai/gateway/internal/repository"
)

// A matter's documents are visible only to its team (repository.DocVisibleSQL).
// Anyone who can view the matter sees who is on the team; its leads and the
// Managing Partner change it. Every change goes through the audit middleware.

func (s *Server) ListMatterTeam(c *gin.Context) {
	type candidate struct {
		ID       string `json:"id"`
		FullName string `json:"full_name"`
		Email    string `json:"email"`
	}
	var members []repository.MatterMember
	candidates := []candidate{}
	canManage := false
	if s.withTenant(c, func(tx pgx.Tx) error {
		ctx := c.Request.Context()
		fileID := c.Param("id")
		if _, err := repository.FileByID(ctx, tx, fileID); err != nil {
			return err
		}
		m, err := repository.ListMatterMembers(ctx, tx, fileID)
		if err != nil {
			return err
		}
		members = m
		if canManage, err = s.canManageTeam(c, tx, fileID); err != nil || !canManage {
			return err
		}
		// Only those who may change the team get the list of people to add.
		users, err := repository.ListUsers(ctx, tx)
		if err != nil {
			return err
		}
		for _, u := range users {
			if u.ClientID == nil && u.Status == "active" {
				candidates = append(candidates, candidate{u.ID, u.FullName, u.Email})
			}
		}
		return nil
	}) {
		c.JSON(http.StatusOK, gin.H{"members": members, "can_manage": canManage, "candidates": candidates})
	}
}

// canManageTeam: the Managing Partner, or a lead of this matter.
func (s *Server) canManageTeam(c *gin.Context, tx pgx.Tx, fileID string) (bool, error) {
	if s.isSenior(c) {
		return true, nil
	}
	return repository.IsMatterLead(c.Request.Context(), tx, fileID, s.claims(c).UserID())
}

func (s *Server) SetMatterTeamMember(c *gin.Context) {
	var in struct {
		Access string `json:"access" binding:"required,oneof=lead member read_only"`
	}
	if err := c.ShouldBindJSON(&in); err != nil {
		badRequest(c, err.Error())
		return
	}
	fileID, userID := c.Param("id"), c.Param("user_id")
	if _, err := uuid.Parse(userID); err != nil {
		badRequest(c, "invalid user id")
		return
	}
	if s.withTenant(c, func(tx pgx.Tx) error {
		ctx := c.Request.Context()
		if _, err := repository.FileByID(ctx, tx, fileID); err != nil {
			return err
		}
		ok, err := s.canManageTeam(c, tx, fileID)
		if err != nil {
			return err
		}
		if !ok {
			c.JSON(http.StatusForbidden, gin.H{"error": "only the matter's lead or the Managing Partner can change its team"})
			return errHandled
		}
		u, err := repository.UserByID(ctx, tx, userID)
		if err == pgx.ErrNoRows {
			c.JSON(http.StatusBadRequest, gin.H{"error": "unknown user"})
			return errHandled
		}
		if err != nil {
			return err
		}
		if u.ClientID != nil || u.Status != "active" {
			c.JSON(http.StatusBadRequest, gin.H{"error": "only active firm members can join a matter's team"})
			return errHandled
		}
		return repository.SetMatterMemberAccess(ctx, tx, fileID, userID, in.Access, s.claims(c).UserID())
	}) {
		c.JSON(http.StatusOK, gin.H{"ok": true})
	}
}

func (s *Server) RemoveMatterTeamMember(c *gin.Context) {
	fileID, userID := c.Param("id"), c.Param("user_id")
	if _, err := uuid.Parse(userID); err != nil {
		badRequest(c, "invalid user id")
		return
	}
	if s.withTenant(c, func(tx pgx.Tx) error {
		ctx := c.Request.Context()
		ok, err := s.canManageTeam(c, tx, fileID)
		if err != nil {
			return err
		}
		if !ok {
			c.JSON(http.StatusForbidden, gin.H{"error": "only the matter's lead or the Managing Partner can change its team"})
			return errHandled
		}
		removed, err := repository.RevokeMatterMember(ctx, tx, fileID, userID)
		if err != nil {
			return err
		}
		if !removed {
			c.JSON(http.StatusNotFound, gin.H{"error": "not on this matter's team"})
			return errHandled
		}
		return nil
	}) {
		c.JSON(http.StatusOK, gin.H{"ok": true})
	}
}

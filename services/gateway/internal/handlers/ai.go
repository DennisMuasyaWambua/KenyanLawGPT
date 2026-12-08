package handlers

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	wakiliv1 "github.com/wakiliai/gateway/gen/wakiliv1"
	"github.com/wakiliai/gateway/internal/grpcclient"
	"github.com/wakiliai/gateway/internal/logging"
	"github.com/wakiliai/gateway/internal/middleware"
	"github.com/wakiliai/gateway/internal/repository"
)

func provenanceJSON(p *wakiliv1.Provenance) gin.H {
	if p == nil {
		return nil
	}
	return gin.H{
		"source_type": p.SourceType.String(),
		"source_id":   p.SourceId,
		"citation":    p.Citation,
		"source_url":  p.SourceUrl,
		"status":      p.Status.String(),
		"court":       p.Court,
		"year":        p.Year,
	}
}

func chunksJSON(chunks []*wakiliv1.ContextChunk) []gin.H {
	out := make([]gin.H, 0, len(chunks))
	for _, ch := range chunks {
		out = append(out, gin.H{
			"chunk_id":   ch.ChunkId,
			"text":       ch.Text,
			"score":      ch.Score,
			"provenance": provenanceJSON(ch.Provenance),
			"metadata":   ch.Metadata,
		})
	}
	return out
}

// aiCtx is the outgoing context for AI calls that read firm documents: besides
// the tenant, it says who is asking so retrieval can honour restricted ones.
func (s *Server) aiCtx(c *gin.Context) context.Context {
	ctx := grpcclient.Ctx(c.Request.Context(), s.tenant(c).ID, middleware.TraceID(c))
	return grpcclient.AsViewer(ctx, s.claims(c).UserID(), s.isSenior(c))
}

// validAsOf accepts an empty value or a YYYY-MM-DD date, answering 400 otherwise.
func validAsOf(c *gin.Context, asOf string) bool {
	if asOf == "" {
		return true
	}
	if _, err := time.Parse(time.DateOnly, asOf); err != nil {
		badRequest(c, "as_of must be a date written YYYY-MM-DD")
		return false
	}
	return true
}

// ResearchQuery runs the hybrid vector+graph retrieval and returns the
// synthesized answer with provenance-tagged citations.
func (s *Server) ResearchQuery(c *gin.Context) {
	var in struct {
		Query             string `json:"query" binding:"required"`
		FileID          string `json:"file_id"`
		TopK              int32  `json:"top_k"`
		IncludeSuperseded bool   `json:"include_superseded"`
		AsOf              string `json:"as_of"`
	}
	if err := c.ShouldBindJSON(&in); err != nil {
		badRequest(c, err.Error())
		return
	}
	if !validAsOf(c, in.AsOf) {
		return
	}
	tenant := s.tenant(c)
	ctx := s.aiCtx(c)
	resp, err := s.AI.Retrieval.Retrieve(ctx, &wakiliv1.TenantScopedQuery{
		Tenant:            grpcclient.TC(tenant.ID, tenant.Plan, tenant.DataResidencyKE),
		Query:             in.Query,
		TopK:              in.TopK,
		IncludeSuperseded: in.IncludeSuperseded,
		FileId:          in.FileID,
		TraceId:           middleware.TraceID(c),
		AsOf:              in.AsOf,
	})
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": "ai service unavailable", "detail": err.Error()})
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"answer":  resp.Answer,
		"intent":  resp.ClassifiedIntent.String(),
		"chunks":  chunksJSON(resp.Chunks),
		"trace_id": resp.TraceId,
	})
}

// startSSE switches the response to Server-Sent Events and returns a writer
// that sends (and flushes) one event per call; event "" is a plain data line.
func startSSE(c *gin.Context) func(event string, payload any) {
	c.Header("Content-Type", "text/event-stream")
	c.Header("Cache-Control", "no-cache")
	c.Header("Connection", "keep-alive")
	c.Header("X-Accel-Buffering", "no")
	flusher, _ := c.Writer.(http.Flusher)
	return func(event string, payload any) {
		buf, err := json.Marshal(payload)
		if err != nil {
			return
		}
		if event != "" {
			fmt.Fprintf(c.Writer, "event: %s\n", event)
		}
		fmt.Fprintf(c.Writer, "data: %s\n\n", buf)
		if flusher != nil {
			flusher.Flush()
		}
	}
}

// ResearchQueryStream is ResearchQuery over SSE: a "sources" event as soon as
// retrieval finishes, then the answer text as the model writes it, then "done".
// The advocate reads the sources and the first sentences while the rest of the
// answer is still being generated.
func (s *Server) ResearchQueryStream(c *gin.Context) {
	var in struct {
		Query             string `json:"query" binding:"required"`
		FileID            string `json:"file_id"`
		TopK              int32  `json:"top_k"`
		IncludeSuperseded bool   `json:"include_superseded"`
		AsOf              string `json:"as_of"`
	}
	if err := c.ShouldBindJSON(&in); err != nil {
		badRequest(c, err.Error())
		return
	}
	if !validAsOf(c, in.AsOf) {
		return
	}
	tenant := s.tenant(c)
	ctx := s.aiCtx(c)
	stream, err := s.AI.Retrieval.RetrieveStream(ctx, &wakiliv1.TenantScopedQuery{
		Tenant:            grpcclient.TC(tenant.ID, tenant.Plan, tenant.DataResidencyKE),
		Query:             in.Query,
		TopK:              in.TopK,
		IncludeSuperseded: in.IncludeSuperseded,
		FileId:            in.FileID,
		TraceId:           middleware.TraceID(c),
		AsOf:              in.AsOf,
	})
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": "ai service unavailable", "detail": err.Error()})
		return
	}
	sse := startSSE(c)
	for {
		ev, err := stream.Recv()
		if err == io.EOF {
			return
		}
		if err != nil {
			logging.L(c.Request.Context()).Error("research stream", "err", err)
			sse("error", gin.H{"error": "the research answer was interrupted — please try again"})
			return
		}
		switch {
		case ev.IsFinal:
			sse("done", gin.H{"trace_id": ev.TraceId})
		case ev.Text != "":
			sse("", gin.H{"text": ev.Text})
		default:
			sse("sources", gin.H{
				"intent": ev.ClassifiedIntent.String(), "chunks": chunksJSON(ev.Chunks), "trace_id": ev.TraceId,
			})
		}
	}
}

// ResearchReasonStream is ResearchReason over SSE: a "trace" event with the
// reasoning steps and evidence, then the answer text, then "done".
func (s *Server) ResearchReasonStream(c *gin.Context) {
	var in struct {
		Query             string `json:"query" binding:"required"`
		FileID            string `json:"file_id"`
		MaxHops           int32  `json:"max_hops"`
		IncludeSuperseded bool   `json:"include_superseded"`
	}
	if err := c.ShouldBindJSON(&in); err != nil {
		badRequest(c, err.Error())
		return
	}
	tenant := s.tenant(c)
	ctx := s.aiCtx(c)
	stream, err := s.AI.Reasoning.ReasonStream(ctx, &wakiliv1.ReasoningRequest{
		Tenant:            grpcclient.TC(tenant.ID, tenant.Plan, tenant.DataResidencyKE),
		Query:             in.Query,
		MaxHops:           in.MaxHops,
		FileId:            in.FileID,
		IncludeSuperseded: in.IncludeSuperseded,
		TraceId:           middleware.TraceID(c),
	})
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": "ai service unavailable", "detail": err.Error()})
		return
	}
	sse := startSSE(c)
	for {
		ev, err := stream.Recv()
		if err == io.EOF {
			return
		}
		if err != nil {
			logging.L(c.Request.Context()).Error("reasoning stream", "err", err)
			sse("error", gin.H{"error": "the reasoning answer was interrupted — please try again"})
			return
		}
		switch {
		case ev.IsFinal:
			sse("done", gin.H{"trace_id": ev.TraceId})
		case ev.Text != "":
			sse("", gin.H{"text": ev.Text})
		default:
			sse("trace", gin.H{"steps": stepsJSON(ev.Steps), "context": chunksJSON(ev.Context), "trace_id": ev.TraceId})
		}
	}
}

func stepsJSON(steps []*wakiliv1.ReasoningStep) []gin.H {
	out := make([]gin.H, 0, len(steps))
	for _, st := range steps {
		out = append(out, gin.H{
			"hop": st.Hop, "description": st.Description,
			"node_ids": st.NodeIds, "edge_types": st.EdgeTypes,
		})
	}
	return out
}

// ResearchReason exposes the multi-hop graph reasoning trace.
func (s *Server) ResearchReason(c *gin.Context) {
	var in struct {
		Query             string `json:"query" binding:"required"`
		FileID          string `json:"file_id"`
		MaxHops           int32  `json:"max_hops"`
		IncludeSuperseded bool   `json:"include_superseded"`
	}
	if err := c.ShouldBindJSON(&in); err != nil {
		badRequest(c, err.Error())
		return
	}
	tenant := s.tenant(c)
	ctx := s.aiCtx(c)
	resp, err := s.AI.Reasoning.Reason(ctx, &wakiliv1.ReasoningRequest{
		Tenant:            grpcclient.TC(tenant.ID, tenant.Plan, tenant.DataResidencyKE),
		Query:             in.Query,
		MaxHops:           in.MaxHops,
		FileId:          in.FileID,
		IncludeSuperseded: in.IncludeSuperseded,
		TraceId:           middleware.TraceID(c),
	})
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": "ai service unavailable", "detail": err.Error()})
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"answer": resp.Answer, "steps": stepsJSON(resp.Steps), "context": chunksJSON(resp.Context), "trace_id": resp.TraceId,
	})
}

var draftDocTypes = map[string]wakiliv1.DraftDocType{
	"pleading":       wakiliv1.DraftDocType_DRAFT_DOC_TYPE_PLEADING,
	"affidavit":      wakiliv1.DraftDocType_DRAFT_DOC_TYPE_AFFIDAVIT,
	"contract":       wakiliv1.DraftDocType_DRAFT_DOC_TYPE_CONTRACT,
	"correspondence": wakiliv1.DraftDocType_DRAFT_DOC_TYPE_CORRESPONDENCE,
	"demand_letter":  wakiliv1.DraftDocType_DRAFT_DOC_TYPE_DEMAND_LETTER,
}

// DraftStream is the end-to-end streaming path: Next.js fetch-stream ->
// this SSE endpoint -> gRPC server-stream -> Python -> LLM tokens.
func (s *Server) DraftStream(c *gin.Context) {
	var in struct {
		DocType      string `json:"doc_type" binding:"required"`
		Title        string `json:"title"`
		Instructions string `json:"instructions" binding:"required"`
		FileID     string `json:"file_id"`
		TemplateID   string `json:"template_id"`
		ContextQuery  string `json:"context_query"`
		OpposingParty string `json:"opposing_party"`
	}
	if err := c.ShouldBindJSON(&in); err != nil {
		badRequest(c, err.Error())
		return
	}
	docType, ok := draftDocTypes[strings.ToLower(in.DocType)]
	if !ok {
		badRequest(c, "doc_type must be one of pleading|affidavit|contract|correspondence|demand_letter")
		return
	}
	tenant := s.tenant(c)
	userID := s.claims(c).UserID()

	ctx := s.aiCtx(c)
	stream, err := s.AI.Drafting.DraftDocument(ctx, &wakiliv1.DraftRequest{
		Tenant:       grpcclient.TC(tenant.ID, tenant.Plan, tenant.DataResidencyKE),
		DocType:      docType,
		Instructions: in.Instructions,
		FileId:     in.FileID,
		TemplateId:   in.TemplateID,
		ContextQuery:  in.ContextQuery,
		OpposingParty: in.OpposingParty,
		TraceId:       middleware.TraceID(c),
	})
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": "ai service unavailable", "detail": err.Error()})
		return
	}

	sse := startSSE(c)
	var full strings.Builder
	var citations []*wakiliv1.Provenance
	var warnings []string
	interrupted := false
	for {
		chunk, err := stream.Recv()
		if err == io.EOF {
			break
		}
		if err != nil {
			logging.L(c.Request.Context()).Error("draft stream", "err", err)
			interrupted = true
			break
		}
		if chunk.Text != "" {
			full.WriteString(chunk.Text)
			sse("", gin.H{"text": chunk.Text})
		}
		if chunk.IsFinal {
			citations, warnings = chunk.Citations, chunk.Warnings
		}
	}
	if interrupted && full.Len() == 0 {
		sse("error", gin.H{"error": "the draft could not be generated, please try again"})
		return
	}
	if interrupted {
		warnings = append(warnings, "Drafting was interrupted: this draft is INCOMPLETE.")
	}

	// Persist the draft with its sources, even if the browser has gone away.
	draftID := uuid.NewString()
	citJSON := make([]gin.H, 0, len(citations))
	for _, p := range citations {
		citJSON = append(citJSON, provenanceJSON(p))
	}
	citBuf, _ := json.Marshal(citJSON)
	if warnings == nil {
		warnings = []string{}
	}
	warnBuf, _ := json.Marshal(warnings)
	title := in.Title
	if title == "" {
		label := strings.ReplaceAll(strings.ToLower(in.DocType), "_", " ")
		title = strings.ToUpper(label[:1]) + label[1:] + " draft"
	}
	var fileID *string
	if in.FileID != "" {
		fileID = &in.FileID
	}
	saveCtx, cancel := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 10*time.Second)
	defer cancel()
	saved := true
	if err := s.DB.WithTenant(saveCtx, tenant.ID, tenant.SchemaName, func(tx pgx.Tx) error {
		return repository.InsertDraft(saveCtx, tx, &repository.Draft{
			ID: draftID, FileID: fileID, DocType: strings.ToLower(in.DocType),
			Title: title, Content: full.String(), Citations: citBuf, Warnings: warnBuf,
			CreatedBy: userID,
		})
	}); err != nil {
		logging.L(c.Request.Context()).Error("persist draft", "err", err)
		saved, draftID = false, ""
		warnings = append(warnings, "This draft could NOT be saved. Copy or download it before leaving the page.")
	}
	sse("done", gin.H{"draft_id": draftID, "saved": saved, "citations": citJSON, "warnings": warnings})
}

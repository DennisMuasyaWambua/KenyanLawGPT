package handlers

import (
	"context"
	"errors"
	"net/http"
	"testing"

	"github.com/gin-gonic/gin"

	"google.golang.org/grpc"
	"google.golang.org/grpc/metadata"

	wakiliv1 "github.com/wakiliai/gateway/gen/wakiliv1"
	"github.com/wakiliai/gateway/internal/auth"
	"github.com/wakiliai/gateway/internal/grpcclient"
	"github.com/wakiliai/gateway/internal/repository"
)

// recordingAI captures the metadata of each AI call and then fails it, so the
// handler returns before it needs a database.
type recordingAI struct {
	wakiliv1.RetrievalServiceClient
	wakiliv1.ReasoningServiceClient
	wakiliv1.DraftingServiceClient
	md metadata.MD
}

func (r *recordingAI) record(ctx context.Context) error {
	r.md, _ = metadata.FromOutgoingContext(ctx)
	return errors.New("stop here")
}

func (r *recordingAI) Retrieve(ctx context.Context, _ *wakiliv1.TenantScopedQuery, _ ...grpc.CallOption) (*wakiliv1.RankedContext, error) {
	return nil, r.record(ctx)
}

func (r *recordingAI) RetrieveStream(ctx context.Context, _ *wakiliv1.TenantScopedQuery, _ ...grpc.CallOption) (grpc.ServerStreamingClient[wakiliv1.RetrievalEvent], error) {
	return nil, r.record(ctx)
}

func (r *recordingAI) Reason(ctx context.Context, _ *wakiliv1.ReasoningRequest, _ ...grpc.CallOption) (*wakiliv1.ReasoningTrace, error) {
	return nil, r.record(ctx)
}

func (r *recordingAI) ReasonStream(ctx context.Context, _ *wakiliv1.ReasoningRequest, _ ...grpc.CallOption) (grpc.ServerStreamingClient[wakiliv1.ReasoningEvent], error) {
	return nil, r.record(ctx)
}

func (r *recordingAI) DraftDocument(ctx context.Context, _ *wakiliv1.DraftRequest, _ ...grpc.CallOption) (grpc.ServerStreamingClient[wakiliv1.DraftChunk], error) {
	return nil, r.record(ctx)
}

func TestAICallsSayWhoIsAsking(t *testing.T) {
	ai := &recordingAI{}
	s := testServer()
	s.AI = &grpcclient.AIClient{Retrieval: ai, Reasoning: ai, Drafting: ai}
	tenant := &repository.Tenant{ID: "t-1"}

	endpoints := []struct {
		name, body string
		handler    func(*Server) func(*gin.Context)
	}{
		{"query", `{"query":"q"}`, func(s *Server) func(*gin.Context) { return s.ResearchQuery }},
		{"query stream", `{"query":"q"}`, func(s *Server) func(*gin.Context) { return s.ResearchQueryStream }},
		{"reason", `{"query":"q"}`, func(s *Server) func(*gin.Context) { return s.ResearchReason }},
		{"reason stream", `{"query":"q"}`, func(s *Server) func(*gin.Context) { return s.ResearchReasonStream }},
		{"draft", `{"doc_type":"affidavit","instructions":"i"}`, func(s *Server) func(*gin.Context) { return s.DraftStream }},
	}
	roles := map[string]string{"Associate": "false", "Managing Partner": "true"}

	for _, e := range endpoints {
		for role, seesAll := range roles {
			ai.md = nil
			w := call(http.MethodPost, "/x", "/x", e.body, e.handler(s), tenant,
				&auth.Claims{UserID: "user-1", Role: role})
			if w.Code != http.StatusBadGateway {
				t.Fatalf("%s: status %d, want 502 from the stub", e.name, w.Code)
			}
			if got := ai.md.Get("x-user-id"); len(got) != 1 || got[0] != "user-1" {
				t.Errorf("%s as %s: x-user-id = %v", e.name, role, got)
			}
			if got := ai.md.Get("x-user-sees-all"); len(got) != 1 || got[0] != seesAll {
				t.Errorf("%s as %s: x-user-sees-all = %v, want %s", e.name, role, got, seesAll)
			}
		}
	}
}

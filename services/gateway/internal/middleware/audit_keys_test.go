package middleware

import (
	"strings"
	"testing"
)

func TestAuditQueryKeysDropsValues(t *testing.T) {
	got := auditQueryKeys("q=John+Kamau&page=2&q=other&client%5Bname%5D=Wanjiku&flag")
	want := []string{"client[name]", "flag", "page", "q"}
	if len(got) != len(want) {
		t.Fatalf("got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("got %v, want %v", got, want)
		}
	}
	for _, k := range got {
		if strings.Contains(k, "Kamau") || strings.Contains(k, "Wanjiku") {
			t.Fatalf("a value leaked into the audit keys: %v", got)
		}
	}
	if keys := auditQueryKeys(""); len(keys) != 0 {
		t.Fatalf("empty query should give no keys, got %v", keys)
	}
}

package ai

import (
	"strings"
	"testing"

	"trace/backend-go/internal/model"
)

func TestClassifyQueryTiers(t *testing.T) {
	cases := []struct {
		q    string
		want QueryTier
	}{
		{"hello!", TierTrivial},
		{"Thanks.", TierTrivial},
		{"what port?", TierSimple},
		{"where is cors configured", TierSimple},
		{"how does the vector search filter work in this repository", TierStandard},
		{"walkthrough the entire architecture end-to-end", TierDeep},
		{"What does X do? And how does Y fail?", TierDeep},
	}
	for _, tc := range cases {
		if got := ClassifyQuery(tc.q); got != tc.want {
			t.Errorf("ClassifyQuery(%q) = %s, want %s", tc.q, got, tc.want)
		}
	}
}

func TestParseGenerationConfigClamping(t *testing.T) {
	hiTemp := 9.5
	lowTok := 10
	hiK := 99
	negThresh := -0.5
	cfg := ParseGenerationConfig(model.ChatMessageRequest{
		Temperature:         &hiTemp,
		MaxTokens:           &lowTok,
		TopK:                &hiK,
		SimilarityThreshold: &negThresh,
	})
	if cfg.Temperature != 1.0 || cfg.MaxTokens != 256 || cfg.TopK != 10 || cfg.SimilarityThreshold != 0.0 {
		t.Fatalf("unexpected clamped config: %+v", cfg)
	}
}

func TestAssembleContextBudgetAndDedup(t *testing.T) {
	line1 := 1
	hits := []model.SearchHit{
		{Content: strings.Repeat("a", 300), Citation: model.Citation{FilePath: "a.go", StartLine: &line1}},
		{Content: strings.Repeat("b", 300), Citation: model.Citation{FilePath: "a.go", StartLine: &line1}}, // duplicate citation
		{Content: strings.Repeat("c", 500), Citation: model.Citation{FilePath: "c.go", StartLine: &line1}}, // exceeds 700 budget
	}
	ctxText, cits := AssembleContext(hits, 700)
	if !strings.Contains(ctxText, "aaa") || !strings.Contains(ctxText, "bbb") || strings.Contains(ctxText, "ccc") {
		t.Fatalf("unexpected context budget output: len=%d", len(ctxText))
	}
	if len(cits) != 1 {
		t.Fatalf("expected deduplicated 1 citation, got %d", len(cits))
	}
}

func TestRepoFileMapAndHybridPathMatching(t *testing.T) {
	raw := `{
		"README.md":"1",
		"SYSTEM_DESIGN.md":"2",
		"backend-go/cmd/server/main.go":"3",
		"backend-go/internal/api/router.go":"4",
		"backend-go/internal/ai/stream.go":"5",
		"backend/src/main/java/App.java":"6",
		"client/app/page.tsx":"7",
		"graphify-out/cache/ast/abc.json":"8"
	}`
	files := ParseIndexedFiles(&raw)
	for _, f := range files {
		if strings.Contains(f, "graphify-out") {
			t.Fatalf("expected graphify-out noise to be excluded, found %q", f)
		}
	}

	repoMap := BuildRepoFileMap(files, 1500)
	for _, want := range []string{"backend-go/", "backend/", "client/", "main.go"} {
		if !strings.Contains(repoMap, want) {
			t.Fatalf("expected repo map to include %q, got:\n%s", want, repoMap)
		}
	}

	matched := MatchFilesByQuery(files, "the go backend", 3)
	if len(matched) == 0 || !strings.HasPrefix(matched[0], "backend-go/") {
		t.Fatalf("expected 'the go backend' to match backend-go/* first, got %v", matched)
	}
}

func TestMergeAndDiversifyPreventsReadmeDomination(t *testing.T) {
	l1, l2, l3, l4 := 1, 50, 100, 1
	vectorHits := []model.SearchHit{
		{Content: "readme 1", Citation: model.Citation{FilePath: "README.md", StartLine: &l1}},
		{Content: "readme 2", Citation: model.Citation{FilePath: "README.md", StartLine: &l2}},
		{Content: "readme 3", Citation: model.Citation{FilePath: "README.md", StartLine: &l3}},
		{Content: "noise", Citation: model.Citation{FilePath: "graphify-out/cache/ast/x.json", StartLine: &l1}},
		{Content: "go main", Citation: model.Citation{FilePath: "backend-go/cmd/server/main.go", StartLine: &l4}},
	}
	pathHits := []model.SearchHit{
		{Content: "go router", Citation: model.Citation{FilePath: "backend-go/internal/api/router.go", StartLine: &l1}},
	}
	merged := MergeAndDiversifyHits(pathHits, vectorHits, 4, 2)
	if len(merged) != 4 {
		t.Fatalf("expected 4 diversified hits, got %d", len(merged))
	}
	readmeCount := 0
	for _, h := range merged {
		if h.Citation.FilePath == "README.md" {
			readmeCount++
		}
		if strings.Contains(h.Citation.FilePath, "graphify-out") {
			t.Fatalf("expected noise path filtered out, got %q", h.Citation.FilePath)
		}
	}
	if readmeCount > 2 {
		t.Fatalf("expected at most 2 README chunks, got %d", readmeCount)
	}
}

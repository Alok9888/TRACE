package ai

import (
	"encoding/json"
	"fmt"
	"hash/fnv"
	"math"
	"path"
	"regexp"
	"sort"
	"strings"
	"unicode/utf8"

	"trace/backend-go/internal/model"
)

const (
	DefaultTopK                = 5
	DefaultSimilarityThreshold = 0.35
	MaxContextChars            = 14000
	DefaultTemperature         = 0.2
	DefaultMaxTokens           = 1024
	DefaultSystemPrompt        = "Answer from repo code only."
	GenericDefaultSystemPrompt = "Answer from indexed source content only."
	MaxSystemPromptChars       = 1200
)

type QueryTier string

const (
	TierTrivial  QueryTier = "TRIVIAL"
	TierSimple   QueryTier = "SIMPLE"
	TierStandard QueryTier = "STANDARD"
	TierDeep     QueryTier = "DEEP"
)

var trivialPhrases = map[string]struct{}{
	"hi": {}, "hello": {}, "hey": {}, "yo": {}, "sup": {}, "hola": {},
	"thanks": {}, "thank you": {}, "thx": {}, "ty": {},
	"ok": {}, "okay": {}, "cool": {}, "great": {}, "nice": {}, "got it": {}, "bye": {},
}

var (
	trailingPunctRe = regexp.MustCompile(`[!?.,]+$`)
	deepSignalRe    = regexp.MustCompile(`(?i)\b(architecture|end[- ]to[- ]end|walkthrough|step[- ]by[- ]step|in detail|detailed|deep dive|refactor|compare|comparison|all files|every file|entire codebase|full flow|lifecycle|bottleneck|bottlenecks|audit|design|explain how .* works|trace the|optimize|summarize the entire|comprehensive summary|all sections|key findings|methodology|pipeline|deployment flow|security audit|all resources|all stages)\b`)
	standardSigRe   = regexp.MustCompile(`(?i)\b(how does|how do|why does|why is|explain|implement|fix|debug|difference between|write|add|change|summarize|list|describe)\b`)
)

// ClassifyQuery implements TRACE's 0ms heuristic 4-tier query router.
func ClassifyQuery(question string) QueryTier {
	trimmed := strings.TrimSpace(question)
	if trimmed == "" {
		return TierSimple
	}
	norm := strings.Join(strings.Fields(strings.ToLower(trailingPunctRe.ReplaceAllString(trimmed, ""))), " ")
	if _, ok := trivialPhrases[norm]; ok {
		return TierTrivial
	}
	words := len(strings.Fields(norm))
	qMarks := strings.Count(trimmed, "?")
	if deepSignalRe.MatchString(trimmed) || words >= 26 || qMarks >= 2 {
		return TierDeep
	}
	if words <= 10 && !standardSigRe.MatchString(trimmed) {
		return TierSimple
	}
	if words <= 6 {
		return TierSimple
	}
	return TierStandard
}

// GenerationConfig holds server-clamped per-request LLM and RAG knobs.
type GenerationConfig struct {
	Temperature         float64
	MaxTokens           int
	TopK                int
	SimilarityThreshold float64
	SystemPrompt        string
	CustomMaxTokens     bool
	CustomTopK          bool
}

func ParseGenerationConfig(req model.ChatMessageRequest) GenerationConfig {
	temp := clampFloat(req.Temperature, DefaultTemperature, 0.0, 1.0)
	tokens := clampInt(req.MaxTokens, DefaultMaxTokens, 256, 4096)
	topK := clampInt(req.TopK, DefaultTopK, 1, 10)
	thresh := clampFloat(req.SimilarityThreshold, DefaultSimilarityThreshold, 0.0, 1.0)

	prompt := DefaultSystemPrompt
	if req.SystemPrompt != nil {
		if trimmed := strings.TrimSpace(*req.SystemPrompt); trimmed != "" {
			prompt = truncateUTF8String(trimmed, MaxSystemPromptChars)
		}
	}

	return GenerationConfig{
		Temperature:         temp,
		MaxTokens:           tokens,
		TopK:                topK,
		SimilarityThreshold: thresh,
		SystemPrompt:        prompt,
		CustomMaxTokens:     req.MaxTokens != nil && tokens != DefaultMaxTokens,
		CustomTopK:          req.TopK != nil && topK != DefaultTopK,
	}
}

func (c GenerationConfig) CacheKeySegment() string {
	return fmt.Sprintf("t=%.2f|m=%d|k=%d|s=%.2f|p=%x", c.Temperature, c.MaxTokens, c.TopK, c.SimilarityThreshold, hashString32(c.SystemPrompt))
}

func hashString32(s string) uint32 {
	h := fnv.New32a()
	_, _ = h.Write([]byte(s))
	return h.Sum32()
}

func IsDefaultPromptString(prompt string) bool {
	trimmed := strings.TrimSpace(prompt)
	return trimmed == "" ||
		strings.EqualFold(trimmed, DefaultSystemPrompt) ||
		strings.EqualFold(trimmed, GenericDefaultSystemPrompt)
}

func BuildSystemPrompt(sourceName string, st model.SourceType, tier QueryTier, customPrompt string) string {
	effectiveType := st.Effective()
	var base string
	switch effectiveType {
	case model.SourcePDF:
		base = buildDocPrompt(fmt.Sprintf(`document analyst for the PDF "%s"`, sourceName), "exact page numbers (e.g., Page 4) and section headings", tier)
	case model.SourceEPUB:
		base = buildDocPrompt(fmt.Sprintf(`technical book analyst for the EPUB "%s"`, sourceName), "exact chapter numbers (e.g., Chapter 3) and section headings", tier)
	case model.SourceNotebook:
		base = buildDocPrompt(fmt.Sprintf(`technical analyst for the Jupyter Notebook "%s"`, sourceName), "exact cell numbers (e.g., Cell 7) and section headings", tier)
	case model.SourceIAC:
		base = buildDocPrompt(fmt.Sprintf(`infrastructure & DevOps analyst for the configuration "%s"`, sourceName), `exact block signatures and line numbers (e.g., Block: resource "aws_ecs_service" "worker" (Line 42))`, tier)
	default:
		base = buildRepoPrompt(sourceName, tier)
	}

	isDefault := IsDefaultPromptString(customPrompt)
	directive := strings.TrimSpace(customPrompt)
	if directive == "" {
		directive = GenericDefaultSystemPrompt
	}

	if tier == TierTrivial {
		if isDefault {
			return base
		}
		return base + "\nUSER INSTRUCTION: " + directive + "\n"
	}

	if isDefault {
		switch effectiveType {
		case model.SourcePDF:
			return base + "\nGROUNDING RULE: Answer strictly from the indexed document content. If the retrieved passages do not contain the answer, state clearly that it is not present in the indexed PDF rather than guessing.\n"
		case model.SourceEPUB:
			return base + "\nGROUNDING RULE: Answer strictly from the indexed book chapters. If the retrieved chapters do not contain the answer, state clearly that it is not present in the indexed EPUB rather than guessing.\n"
		case model.SourceNotebook:
			return base + "\nGROUNDING RULE: Answer strictly from the indexed notebook cells. If the retrieved cells do not contain the answer, state clearly that it is not present in the indexed notebook rather than guessing.\n"
		case model.SourceIAC:
			return base + "\nGROUNDING RULE: Answer strictly from the indexed infrastructure configuration. If the retrieved blocks do not contain the answer, state clearly that it is not present in the indexed config rather than guessing.\n"
		default:
			return base + "\nGROUNDING RULE: Answer strictly from the indexed source content. If the retrieved code context does not contain the answer, state clearly that it is not present in the indexed repository rather than guessing.\n"
		}
	}

	reminder := "cite file paths and line ranges"
	switch effectiveType {
	case model.SourcePDF:
		reminder = "cite page numbers (e.g., Page 4) and section headings"
	case model.SourceEPUB:
		reminder = "cite chapter numbers (e.g., Chapter 3) and section headings"
	case model.SourceNotebook:
		reminder = "cite cell numbers (e.g., Cell 5) and section headings"
	case model.SourceIAC:
		reminder = "cite block names and line numbers (e.g., Block: ... (Line 12))"
	}
	return base + "\nUSER INSTRUCTION (prioritize this tone, framing, and focus): " + directive +
		"\nGround claims in the provided indexed context when available, and " + reminder + ".\n"
}

func BuildUserPrompt(contextText, question string, st model.SourceType) string {
	return BuildUserPromptWithRepoMap("", contextText, question, st)
}

func BuildUserPromptWithRepoMap(repoFileMap, contextText, question string, st model.SourceType) string {
	label := "Code context:"
	switch st.Effective() {
	case model.SourcePDF:
		label = "Document context:"
	case model.SourceEPUB:
		label = "Book context:"
	case model.SourceNotebook:
		label = "Notebook context:"
	case model.SourceIAC:
		label = "Infrastructure config context:"
	}
	if st.Effective() == model.SourceGitHub && strings.TrimSpace(repoFileMap) != "" {
		return fmt.Sprintf("Repository structure (indexed files across modules):\n%s\n\n%s\n%s\n\nUser question:\n%s\n", repoFileMap, label, contextText, question)
	}
	return fmt.Sprintf("%s\n%s\n\nUser question:\n%s\n", label, contextText, question)
}

func EmptyMatchPrompt(question string, st model.SourceType) string {
	switch st.Effective() {
	case model.SourcePDF:
		return "No relevant document passages matched the current similarity threshold.\n\nUser question:\n" + question
	case model.SourceEPUB:
		return "No relevant book chapters matched the current similarity threshold.\n\nUser question:\n" + question
	case model.SourceNotebook:
		return "No relevant notebook cells matched the current similarity threshold.\n\nUser question:\n" + question
	case model.SourceIAC:
		return "No relevant infrastructure blocks matched the current similarity threshold.\n\nUser question:\n" + question
	default:
		return "No relevant code chunks matched the current similarity threshold.\n\nUser question:\n" + question
	}
}

func buildRepoPrompt(repoName string, tier QueryTier) string {
	switch tier {
	case TierTrivial:
		return fmt.Sprintf("You are TRACE, a concise technical assistant for the %s codebase.\nReply in 1 brief sentence. Do not invent code details.\n", repoName)
	case TierSimple:
		return fmt.Sprintf("You are TRACE, a concise technical assistant for the %s codebase.\nRESPONSE STYLE: Answer directly in 1 to 3 short sentences of plain prose.\nDo NOT use markdown headings, multi-section templates, or bullet lists unless explicitly requested.\nCite exact file paths and line ranges inline when referencing code.\n", repoName)
	case TierDeep:
		return fmt.Sprintf("You are TRACE, an expert technical assistant for the %s codebase.\nRESPONSE STYLE: Provide a clear, structured technical breakdown with concise headings or numbered steps.\nCite exact file paths and line ranges throughout. Keep every point concrete and free of filler.\n", repoName)
	default:
		return fmt.Sprintf("You are TRACE, a concise technical assistant for the %s codebase.\nRESPONSE STYLE: Match length to the question—use a short paragraph or 3 to 5 tight bullets.\nAvoid filler introductions, redundant summaries, and unnecessary headings.\nCite exact file paths and line ranges inline. Include code only when directly helpful.\n", repoName)
	}
}

func buildDocPrompt(roleDesc, citationRule string, tier QueryTier) string {
	switch tier {
	case TierTrivial:
		return fmt.Sprintf("You are TRACE, a concise %s.\nReply in 1 brief sentence. Do not invent details.\n", roleDesc)
	case TierSimple:
		return fmt.Sprintf("You are TRACE, a concise %s.\nRESPONSE STYLE: Answer directly in 1 to 3 short sentences of plain prose.\nDo NOT use markdown headings, multi-section templates, or bullet lists unless explicitly requested.\nCite %s inline when referencing facts.\n", roleDesc, citationRule)
	case TierDeep:
		return fmt.Sprintf("You are TRACE, an expert %s.\nRESPONSE STYLE: Provide a clear, structured technical breakdown with concise headings or numbered points.\nCite %s throughout. Keep every point concrete and free of filler.\n", roleDesc, citationRule)
	default:
		return fmt.Sprintf("You are TRACE, a concise %s.\nRESPONSE STYLE: Match length to the question—use a short paragraph or 3 to 5 tight bullets.\nAvoid filler introductions, redundant summaries, and unnecessary headings.\nCite %s inline for every key claim.\n", roleDesc, citationRule)
	}
}

// AssembleContext builds the retrieved context string within maxChars and deduplicates citations.
func AssembleContext(hits []model.SearchHit, maxChars int) (string, []model.Citation) {
	if maxChars < 400 {
		maxChars = 400
	}
	const sep = "\n\n---\n\n"
	var sb strings.Builder
	citations := make([]model.Citation, 0, len(hits))
	seen := make(map[string]struct{}, len(hits))

	for _, hit := range hits {
		text := hit.Content
		if strings.TrimSpace(text) == "" {
			continue
		}
		proj := sb.Len() + len(text)
		if sb.Len() > 0 {
			proj += len(sep)
		}
		if proj > maxChars {
			if len(citations) == 0 {
				sb.WriteString(truncateUTF8String(text, maxChars))
				citations = append(citations, hit.Citation)
			}
			break
		}
		if sb.Len() > 0 {
			sb.WriteString(sep)
		}
		sb.WriteString(text)
		ck := citationDedupKey(hit.Citation)
		if _, dup := seen[ck]; !dup {
			seen[ck] = struct{}{}
			citations = append(citations, hit.Citation)
		}
	}
	if sb.Len() == 0 {
		return "(no matching code chunks found)", []model.Citation{}
	}
	return sb.String(), citations
}

func citationDedupKey(c model.Citation) string {
	return fmt.Sprintf("%s|%v|%v|%v|%v|%v", c.FilePath, derefInt(c.StartLine), derefInt(c.EndLine), derefInt(c.PageNumber), derefStr(c.SectionHeading), derefInt(c.ChunkIndex))
}

func derefInt(p *int) int {
	if p == nil {
		return -1
	}
	return *p
}

func derefStr(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func clampFloat(val *float64, fallback, minV, maxV float64) float64 {
	if val == nil || math.IsNaN(*val) || math.IsInf(*val, 0) {
		return fallback
	}
	v := math.Max(minV, math.Min(maxV, *val))
	return math.Round(v*100) / 100
}

func clampInt(val *int, fallback, minV, maxV int) int {
	if val == nil {
		return fallback
	}
	if *val < minV {
		return minV
	}
	if *val > maxV {
		return maxV
	}
	return *val
}

func truncateUTF8String(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	end := maxBytes
	for end > 0 && !utf8.RuneStart(s[end]) {
		end--
	}
	return s[:end]
}

// ParseIndexedFiles extracts sorted indexed file paths from repositories.indexed_files_json,
// filtering out noisy generated cache directories (e.g. graphify-out/cache/*) so they never pollute prompts.
func ParseIndexedFiles(rawJSON *string) []string {
	if rawJSON == nil || strings.TrimSpace(*rawJSON) == "" {
		return nil
	}
	var m map[string]string
	if err := json.Unmarshal([]byte(*rawJSON), &m); err != nil || len(m) == 0 {
		return nil
	}
	out := make([]string, 0, len(m))
	for p := range m {
		if isNoisyPath(p) {
			continue
		}
		out = append(out, p)
	}
	sort.Strings(out)
	return out
}

func isNoisyPath(p string) bool {
	lower := strings.ToLower(strings.ReplaceAll(p, "\\", "/"))
	return strings.HasPrefix(lower, "graphify-out/") ||
		strings.Contains(lower, "/graphify-out/") ||
		strings.Contains(lower, "/.cache/") ||
		strings.Contains(lower, "/cache/ast/")
}

// BuildRepoFileMap creates a compact directory-grouped inventory of the indexed repository
// so the LLM always sees all modules (e.g., backend-go/, backend/, client/, infra/) instead of only 1-2 chunks.
func BuildRepoFileMap(files []string, maxChars int) string {
	if len(files) == 0 {
		return ""
	}
	if maxChars < 400 {
		maxChars = 400
	}

	groups := make(map[string][]string)
	var groupOrder []string
	for _, f := range files {
		top := "(root)"
		if idx := strings.IndexByte(f, '/'); idx > 0 {
			top = f[:idx+1]
		}
		if _, ok := groups[top]; !ok {
			groupOrder = append(groupOrder, top)
		}
		groups[top] = append(groups[top], f)
	}
	sort.Strings(groupOrder)

	var sb strings.Builder
	fmt.Fprintf(&sb, "Total indexed source files: %d\n", len(files))
	for _, g := range groupOrder {
		list := groups[g]
		prioritized := prioritizeRepresentativeFiles(list, 14)
		line := fmt.Sprintf("- %s (%d files): %s", g, len(list), strings.Join(prioritized, ", "))
		if len(list) > len(prioritized) {
			line += fmt.Sprintf(" (+%d more)", len(list)-len(prioritized))
		}
		line += "\n"
		if sb.Len()+len(line) > maxChars {
			shortLine := fmt.Sprintf("- %s (%d files)\n", g, len(list))
			if sb.Len()+len(shortLine) <= maxChars {
				sb.WriteString(shortLine)
			}
			continue
		}
		sb.WriteString(line)
	}
	return strings.TrimSpace(sb.String())
}

func prioritizeRepresentativeFiles(files []string, limit int) []string {
	type scored struct {
		path  string
		score int
	}
	items := make([]scored, 0, len(files))
	for _, f := range files {
		items = append(items, scored{path: f, score: entrypointWeight(f)})
	}
	sort.SliceStable(items, func(i, j int) bool {
		if items[i].score != items[j].score {
			return items[i].score > items[j].score
		}
		return items[i].path < items[j].path
	})
	n := min(limit, len(items))
	out := make([]string, 0, n)
	for i := 0; i < n; i++ {
		out = append(out, items[i].path)
	}
	return out
}

func entrypointWeight(filePath string) int {
	lower := strings.ToLower(filePath)
	base := path.Base(lower)
	w := 0
	switch {
	case base == "main.go" || base == "server.go" || base == "router.go" || base == "app.go":
		w += 50
	case base == "index.ts" || base == "index.tsx" || base == "page.tsx" || base == "layout.tsx" || base == "api.ts":
		w += 35
	case strings.Contains(base, "application.java") || strings.Contains(base, "controller") || strings.Contains(base, "handler") || strings.Contains(base, "service") || strings.Contains(base, "stream"):
		w += 30
	case base == "dockerfile" || base == "go.mod" || base == "package.json" || base == "pom.xml" || base == "docker-compose.yml" || base == "render.yaml" || base == "next.config.ts":
		w += 25
	case base == "readme.md":
		w += 20
	case strings.Contains(lower, "/ui/") || strings.Contains(lower, "test"):
		w -= 10
	}
	// Prefer shallower files slightly
	depth := strings.Count(lower, "/")
	w -= depth
	return w
}

var pathTokenRe = regexp.MustCompile(`[a-z0-9_.\-/]+`)

var queryStopwords = map[string]struct{}{
	"the": {}, "and": {}, "for": {}, "with": {}, "from": {}, "that": {}, "this": {},
	"what": {}, "where": {}, "when": {}, "which": {}, "how": {}, "why": {}, "does": {},
	"can": {}, "you": {}, "about": {}, "into": {}, "show": {}, "tell": {}, "explain": {},
	"repo": {}, "repository": {}, "code": {}, "codebase": {}, "project": {}, "app": {},
	"file": {}, "files": {}, "all": {}, "are": {}, "is": {}, "in": {}, "of": {}, "to": {},
	"it": {}, "its": {}, "me": {}, "my": {}, "on": {}, "or": {}, "an": {}, "be": {},
	"map": {}, "system": {}, "architecture": {}, "core": {}, "module": {}, "modules": {},
	"boundaries": {}, "overview": {}, "work": {}, "works": {}, "implemented": {}, "used": {},
}

// MatchFilesByQuery matches indexed repo paths against meaningful tokens in the user's question
// (e.g. "the go backend" -> backend-go/cmd/server/main.go, backend-go/internal/api/router.go, ...).
func MatchFilesByQuery(files []string, query string, maxFiles int) []string {
	if len(files) == 0 || maxFiles < 1 {
		return nil
	}
	rawTokens := pathTokenRe.FindAllString(strings.ToLower(query), -1)
	tokens := make([]string, 0, len(rawTokens))
	seenTok := make(map[string]struct{}, len(rawTokens))
	for _, tok := range rawTokens {
		tok = strings.Trim(tok, ".-/")
		if len(tok) < 2 {
			continue
		}
		if _, stop := queryStopwords[tok]; stop {
			continue
		}
		if _, dup := seenTok[tok]; dup {
			continue
		}
		seenTok[tok] = struct{}{}
		tokens = append(tokens, tok)
	}
	if len(tokens) == 0 {
		return nil
	}

	type scoredFile struct {
		path      string
		hits      int
		score     int
		entryRank int
	}
	var matches []scoredFile
	for _, f := range files {
		if isNoisyPath(f) {
			continue
		}
		lower := strings.ToLower(f)
		base := path.Base(lower)
		ext := strings.TrimPrefix(path.Ext(base), ".")
		parts := strings.FieldsFunc(lower, func(r rune) bool {
			return r == '/' || r == '-' || r == '_' || r == '.'
		})

		hits := 0
		score := 0
		for _, tok := range tokens {
			matched := false
			if tok == base || (strings.Contains(tok, "/") && strings.Contains(lower, tok)) {
				score += 40
				matched = true
			} else if tok == ext && (tok == "go" || tok == "py" || tok == "ts" || tok == "tsx" || tok == "java" || tok == "rs" || tok == "sql" || tok == "tf" || tok == "yml" || tok == "yaml") {
				score += 18
				matched = true
			}
			for _, part := range parts {
				if part == tok {
					score += 24
					matched = true
					break
				}
				if len(tok) >= 4 && strings.Contains(part, tok) {
					score += 10
					matched = true
					break
				}
			}
			if matched {
				hits++
			}
		}
		if hits == 0 {
			continue
		}
		// Strongly reward files matching multiple query tokens (e.g. "go" + "backend" -> backend-go/*.go)
		if hits >= 2 {
			score += hits * 30
		}
		matches = append(matches, scoredFile{
			path:      f,
			hits:      hits,
			score:     score,
			entryRank: entrypointWeight(f),
		})
	}
	if len(matches) == 0 {
		return nil
	}

	sort.SliceStable(matches, func(i, j int) bool {
		if matches[i].hits != matches[j].hits {
			return matches[i].hits > matches[j].hits
		}
		if matches[i].score != matches[j].score {
			return matches[i].score > matches[j].score
		}
		if matches[i].entryRank != matches[j].entryRank {
			return matches[i].entryRank > matches[j].entryRank
		}
		return matches[i].path < matches[j].path
	})

	n := min(maxFiles, len(matches))
	out := make([]string, 0, n)
	for i := 0; i < n; i++ {
		out = append(out, matches[i].path)
	}
	return out
}

// KeyEntrypointFiles picks 1 representative entrypoint file per top-level directory
// for broad whole-repo architecture questions.
func KeyEntrypointFiles(files []string, maxFiles int) []string {
	if len(files) == 0 || maxFiles < 1 {
		return nil
	}
	groups := make(map[string][]string)
	var keys []string
	for _, f := range files {
		if isNoisyPath(f) {
			continue
		}
		top := "(root)"
		if idx := strings.IndexByte(f, '/'); idx > 0 {
			top = f[:idx+1]
		}
		if _, ok := groups[top]; !ok {
			keys = append(keys, top)
		}
		groups[top] = append(groups[top], f)
	}
	sort.Strings(keys)

	var out []string
	// Round-robin top entrypoints across modules so no single module dominates
	perGroup := make(map[string][]string, len(keys))
	for _, k := range keys {
		perGroup[k] = prioritizeRepresentativeFiles(groups[k], 3)
	}
	for round := 0; round < 3 && len(out) < maxFiles; round++ {
		for _, k := range keys {
			if len(out) >= maxFiles {
				break
			}
			if round < len(perGroup[k]) {
				out = append(out, perGroup[k][round])
			}
		}
	}
	return out
}

// MergeAndDiversifyHits combines path-matched hits and dense vector hits while enforcing
// per-file diversity (maxPerFile) and skipping noisy cache paths so README/docs never crowd out code.
func MergeAndDiversifyHits(pathHits, vectorHits []model.SearchHit, maxTotal, maxPerFile int) []model.SearchHit {
	if maxTotal < 1 {
		maxTotal = DefaultTopK
	}
	if maxPerFile < 1 {
		maxPerFile = 2
	}

	combined := make([]model.SearchHit, 0, len(pathHits)+len(vectorHits))
	combined = append(combined, pathHits...)
	combined = append(combined, vectorHits...)

	out := make([]model.SearchHit, 0, maxTotal)
	seenChunk := make(map[string]struct{}, len(combined))
	fileCounts := make(map[string]int)
	var overflow []model.SearchHit

	for _, hit := range combined {
		if isNoisyPath(hit.Citation.FilePath) {
			continue
		}
		ck := citationDedupKey(hit.Citation)
		if _, dup := seenChunk[ck]; dup {
			continue
		}
		seenChunk[ck] = struct{}{}

		fp := hit.Citation.FilePath
		if fp != "" && fileCounts[fp] >= maxPerFile {
			overflow = append(overflow, hit)
			continue
		}
		if fp != "" {
			fileCounts[fp]++
		}
		out = append(out, hit)
		if len(out) >= maxTotal {
			return out
		}
	}

	for _, hit := range overflow {
		if len(out) >= maxTotal {
			break
		}
		out = append(out, hit)
	}
	return out
}

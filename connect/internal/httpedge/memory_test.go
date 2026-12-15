package httpedge

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/fakoli/anvil-serving/connect/internal/browseridentity"
	"github.com/fakoli/anvil-serving/connect/internal/config"
	"github.com/fakoli/anvil-serving/connect/internal/session"
)

type memoryDeadlineAuthority struct {
	*routerHomeStub
	checks        int
	expireOnCheck int
}

func (s *memoryDeadlineAuthority) CheckRouterPrincipal(id string, generation uint64, epoch string) error {
	s.checks++
	if s.checks == s.expireOnCheck {
		time.Sleep(time.Until(s.admitted.ExpiresAt) + time.Millisecond)
	}
	return s.routerHomeStub.CheckRouterPrincipal(id, generation, epoch)
}

func TestMemorySessionExpiresDuringAccountCheck(t *testing.T) {
	for _, expireOnCheck := range []int{1, 2} {
		t.Run(map[int]string{1: "before dispatch", 2: "before response"}[expireOnCheck], func(t *testing.T) {
			declaration := browserDeclaration("none")
			declaration.PortalHost = "home.example.test"
			principal := "human:" + strings.Repeat("a", 64)
			stub := &routerHomeStub{homeStub: &homeStub{&portalStub{browserAuthorityStub: newBrowserAuthorityStub(), human: session.Human{ID: principal, Generation: 1}}}}
			stub.admitted = session.Admission{Principal: principal, PrincipalGeneration: 1, SessionID: strings.Repeat("1", 32), SessionGeneration: 1, Resource: homeSessionResource, Host: declaration.PortalHost, Epoch: strings.Repeat("e", 64), ExpiresAt: time.Now().Truncate(time.Second).Add(2 * time.Second)}
			authority := &memoryDeadlineAuthority{routerHomeStub: stub, expireOnCheck: expireOnCheck}
			calls := 0
			broker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				_, _ = io.WriteString(w, `{"proposals":[{"id":"proposal-1","digest":"`+strings.Repeat("d", 64)+`","action":"publish"}]}`)
			}))
			defer broker.Close()
			home, err := NewHome(declaration, authority)
			if err != nil {
				t.Fatal(err)
			}
			secret := base64.RawURLEncoding.EncodeToString([]byte(strings.Repeat("s", 32)))
			if err := home.ConfigureRouterKeys(config.RouterKeys{URL: broker.URL, SecretEnv: "SIGNING", CheckEnv: "CHECK"}, secret, strings.Repeat("c", 43)); err != nil {
				t.Fatal(err)
			}
			r := browserRequest("GET", memoryPath, nil)
			r.Host = declaration.PortalHost
			r.AddCookie(&http.Cookie{Name: BrowserSessionCookie, Value: "opaque-session"})
			w := httptest.NewRecorder()
			home.ServeHTTP(w, r)
			if w.Code != http.StatusUnauthorized || strings.Contains(w.Body.String(), "proposal-1") || calls != expireOnCheck-1 {
				t.Fatalf("status=%d calls=%d body=%q", w.Code, calls, w.Body.String())
			}
		})
	}
}

func TestMemoryHomeBindsHumanDecisionAndRechecks(t *testing.T) {
	declaration := browserDeclaration("none")
	declaration.PortalHost = "home.example.test"
	principal := "human:" + strings.Repeat("a", 64)
	declaration.BrowserAdministration = &config.BrowserAdministration{BrowserResource: "dash", Operators: []string{principal}}
	authority := &routerHomeStub{homeStub: &homeStub{&portalStub{browserAuthorityStub: newBrowserAuthorityStub(), human: session.Human{ID: principal, Username: "member", Generation: 1, Resources: []string{"dash"}}}}}
	authority.admitted = session.Admission{Principal: principal, PrincipalGeneration: 1, SessionID: strings.Repeat("1", 32), SessionGeneration: 1, Resource: homeSessionResource, Host: declaration.PortalHost, Epoch: strings.Repeat("e", 64), ExpiresAt: time.Now().Add(time.Hour)}
	id, revision := "proposal-1", strings.Repeat("d", 64)
	calls := 0
	revoke, inject, largeReview := false, false, false
	expectedText := "redacted"
	broker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		body, _ := io.ReadAll(r.Body)
		digest := sha256.Sum256(body)
		if r.Method != "POST" || r.URL.RequestURI() != "/v1/connect/memory?body_sha256="+hex.EncodeToString(digest[:]) || r.Host != declaration.PortalHost || r.Header.Get("Cookie") != "" || r.Header.Get("Authorization") != "" {
			t.Error("incorrect scoped broker request")
		}
		token := r.Header.Get(browseridentity.Header)
		if !browseridentity.ValidWire(token) {
			t.Error("missing assertion")
		}
		raw, _ := base64.RawURLEncoding.DecodeString(strings.Split(token, ".")[1])
		var claims map[string]any
		_ = json.Unmarshal(raw, &claims)
		target := sha256.Sum256([]byte(r.URL.RequestURI()))
		if claims["sub"] != principal || claims["role"] != "member" || claims["resource"] != "router-keys" || claims["epoch"] != strings.Repeat("f", 64) || claims["target_sha256"] != hex.EncodeToString(target[:]) {
			t.Error("wrong delegated identity")
		}
		var op memoryRequest
		_ = json.Unmarshal(body, &op)
		if revoke {
			authority.human.Disabled = true
		}
		w.Header().Set("Content-Type", "application/json")
		switch op.Operation {
		case "list":
			_ = json.NewEncoder(w).Encode(map[string]any{"proposals": []any{map[string]string{"id": id, "digest": revision, "action": "publish"}}})
		case "review":
			if op.ProposalID == "foreign" {
				w.WriteHeader(403)
				return
			}
			value := map[string]any{"id": id, "digest": revision, "action": "publish", "source_id": "source", "source_revision": "r1", "source_digest": revision, "audience": []string{"personal"}, "proposed_text": "reviewable", "evidence": map[string]any{"before": "prior", "uncertainty": "", "complete": true}}
			if inject {
				value["private_bank"] = "hidden"
			}
			if largeReview {
				value["proposed_text"] = strings.Repeat("\x01", 16383) + "x"
				value["evidence"] = map[string]any{"before": strings.Repeat("\x01", 8191) + "x", "uncertainty": strings.Repeat("\x01", 1023) + "x", "complete": true}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"proposal": value})
		case "history":
			_ = json.NewEncoder(w).Encode(map[string]any{"decisions": []any{map[string]string{"id": id, "action": "correction", "status": "approved", "source_revision": "r1"}}})
		case "reconcile_publication":
			value := map[string]string{"id": id, "status": "applied"}
			if inject {
				value["job_receipt"] = "private"
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"publication": value})
		case "decide":
			if op.ReviewedText != expectedText {
				t.Error("reviewed text was not preserved")
			}
			if op.ExpectedDigest != revision {
				w.WriteHeader(409)
				return
			}
			status := "approved"
			if op.Decision == "reject" {
				status = "rejected"
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"proposal": map[string]string{"id": id, "status": status}})
		}
	}))
	defer broker.Close()
	home, err := NewHome(declaration, authority)
	if err != nil {
		t.Fatal(err)
	}
	secret := base64.RawURLEncoding.EncodeToString([]byte(strings.Repeat("s", 32)))
	if err := home.ConfigureRouterKeys(config.RouterKeys{URL: broker.URL, SecretEnv: "SIGNING", CheckEnv: "CHECK"}, secret, strings.Repeat("c", 43)); err != nil {
		t.Fatal(err)
	}
	request := func(method, body, csrf, origin, cookie string) *httptest.ResponseRecorder {
		r := browserRequest(method, memoryPath, strings.NewReader(body))
		r.Host = declaration.PortalHost
		if body != "" {
			r.Header.Set("Content-Type", "application/json")
		}
		if csrf != "" {
			r.Header.Set("X-CSRF-Token", csrf)
		}
		if origin != "" {
			r.Header.Set("Origin", origin)
		}
		if cookie != "" {
			r.AddCookie(&http.Cookie{Name: BrowserSessionCookie, Value: cookie})
		}
		w := httptest.NewRecorder()
		home.ServeHTTP(w, r)
		return w
	}
	view := request("GET", "", "", "", "opaque-session")
	if view.Code != 200 || !strings.Contains(view.Body.String(), id) {
		t.Fatalf("list: %d", view.Code)
	}
	csrf := view.Header().Get("X-CSRF-Token")
	review := `{"operation":"review","proposal_id":"proposal-1"}`
	if got := request("POST", review, csrf, "https://home.example.test", "opaque-session"); got.Code != 200 || !strings.Contains(got.Body.String(), "reviewable") {
		t.Fatalf("review: %d", got.Code)
	}
	if got := request("POST", `{"operation":"history"}`, csrf, "https://home.example.test", "opaque-session"); got.Code != 200 || !strings.Contains(got.Body.String(), "approved") {
		t.Fatalf("history: %d", got.Code)
	}
	settle := `{"operation":"reconcile_publication","proposal_id":"proposal-1"}`
	const homeOrigin = "https://home.example.test"
	if got := request("POST", settle, csrf, homeOrigin, "opaque-session"); got.Code != 200 || !strings.Contains(got.Body.String(), "applied") {
		t.Fatalf("publication settlement: %d", got.Code)
	}
	beforeSettlement := calls
	for _, payload := range []string{
		`{"operation":"reconcile_publication"}`,
		`{"operation":"reconcile_publication","proposal_id":"proposal-1","receipt":"private"}`,
	} {
		if got := request("POST", payload, csrf, homeOrigin, "opaque-session"); got.Code != 400 || calls != beforeSettlement {
			t.Fatalf("invalid publication settlement: %d", got.Code)
		}
	}
	if got := request("POST", settle, "wrong", homeOrigin, "opaque-session"); got.Code != 403 || calls != beforeSettlement {
		t.Fatalf("publication settlement without CSRF: %d", got.Code)
	}
	inject = true
	if got := request("POST", settle, csrf, homeOrigin, "opaque-session"); got.Code != 503 || strings.Contains(got.Body.String(), "private") {
		t.Fatalf("publication settlement with private fields: %d", got.Code)
	}
	inject = false
	if got := request("POST", `{"operation":"review","proposal_id":"foreign"}`, csrf, "https://home.example.test", "opaque-session"); got.Code != 403 {
		t.Fatalf("foreign proposal: %d", got.Code)
	}
	for _, decision := range []string{"approve", "reject"} {
		body := `{"operation":"decide","proposal_id":"proposal-1","decision":"` + decision + `","expected_digest":"` + revision + `","reviewed_text":"redacted"}`
		if got := request("POST", body, csrf, "https://home.example.test", "opaque-session"); got.Code != 200 {
			t.Fatalf("decision %s: %d", decision, got.Code)
		}
		if got := request("POST", strings.Replace(body, revision, strings.Repeat("f", 64), 1), csrf, "https://home.example.test", "opaque-session"); got.Code != 409 {
			t.Fatalf("stale: %d", got.Code)
		}
	}
	largeReview = true
	if got := request("POST", review, csrf, "https://home.example.test", "opaque-session"); got.Code != 200 {
		t.Fatalf("large review: %d", got.Code)
	}
	largeReview = false
	expectedText = strings.Repeat("<", 6000)
	rawBrowserBody := `{"operation":"decide","proposal_id":"proposal-1","decision":"approve","expected_digest":"` + revision + `","reviewed_text":"` + expectedText + `"}`
	if got := request("POST", rawBrowserBody, csrf, "https://home.example.test", "opaque-session"); got.Code != 200 {
		t.Fatalf("unescaped browser body: %d", got.Code)
	}
	for _, text := range []string{strings.Repeat("<", 6000), strings.Repeat("<", 16384), strings.Repeat("😀", 4096), strings.Repeat("\x01", 16383) + "x"} {
		expectedText = text
		encoded, err := json.Marshal(memoryRequest{Operation: "decide", ProposalID: id, Decision: "approve", ExpectedDigest: revision, ReviewedText: text})
		if err != nil || len(encoded) > maxMemoryBody {
			t.Fatal("legal text exceeded request bound")
		}
		if got := request("POST", string(encoded), csrf, "https://home.example.test", "opaque-session"); got.Code != 200 {
			t.Fatalf("bounded text length %d: %d", len(text), got.Code)
		}
	}
	expectedText = "redacted"
	overlong, _ := json.Marshal(memoryRequest{Operation: "decide", ProposalID: id, Decision: "approve", ExpectedDigest: revision, ReviewedText: strings.Repeat("x", 16385)})
	beforeOverlong := calls
	if got := request("POST", string(overlong), csrf, "https://home.example.test", "opaque-session"); got.Code != 400 || calls != beforeOverlong {
		t.Fatalf("overlong text: %d", got.Code)
	}
	before := calls
	for _, input := range []struct{ body, token, origin, cookie string }{
		{review, "wrong", "https://home.example.test", "opaque-session"}, {review, csrf, "https://evil.example.test", "opaque-session"},
		{`{"operation":"review","proposal_id":"proposal-1","principal":"other"}`, csrf, "https://home.example.test", "opaque-session"},
		{review, csrf, "https://home.example.test", ""},
	} {
		if got := request("POST", input.body, input.token, input.origin, input.cookie); got.Code < 400 {
			t.Fatalf("unsafe request: %d", got.Code)
		}
	}
	if calls != before {
		t.Fatal("unauthorized request reached broker")
	}
	inject = true
	if got := request("POST", review, csrf, "https://home.example.test", "opaque-session"); got.Code != 503 || strings.Contains(got.Body.String(), "hidden") {
		t.Fatalf("untrusted response: %d", got.Code)
	}
	inject, revoke = false, true
	if got := request("POST", review, csrf, "https://home.example.test", "opaque-session"); got.Code != 401 || strings.Contains(got.Body.String(), "reviewable") {
		t.Fatalf("late account change: %d", got.Code)
	}
}

func TestMemoryResultRejectsUnsafeEvidenceAndHistory(t *testing.T) {
	digest := strings.Repeat("a", 64)
	review := memoryRequest{Operation: "review", ProposalID: "proposal"}
	prefix := `{"proposal":{"id":"proposal","digest":"` + digest + `","action":"correction","source_id":"doc","source_revision":"r1","source_digest":"` + digest + `","audience":["owner"],"proposed_text":"new","evidence":`
	for _, evidence := range []string{
		`{"before":"","uncertainty":"","complete":true}`,
		`{"before":"safe","uncertainty":"","complete":true,"secret":"hidden"}`,
		`{"before":null,"uncertainty":"","complete":false}`,
	} {
		if _, err := memoryResult([]byte(prefix+evidence+`}}`), review); err == nil {
			t.Fatalf("accepted unsafe evidence %s", evidence)
		}
	}
	if _, err := memoryResult([]byte(prefix+`{"before":"","uncertainty":"","complete":false}}}`), review); err != nil {
		t.Fatal("rejected explicit incomplete evidence")
	}
	history := memoryRequest{Operation: "history"}
	for _, body := range []string{
		`{"decisions":[{"id":"p","action":"correction","status":"approved","source_revision":"r1","reviewed_text":"secret"}]}`,
		`{"decisions":[{"id":"p","action":"correction","status":"pending","source_revision":"r1"}]}`,
		`{"decisions":[{"id":"p","action":"publish","status":"rejected","source_revision":"r1","publication_status":"applied"}]}`,
		`{"decisions":[{"id":"p","action":"correction","status":"approved","source_revision":"r1","publication_status":"applied"}]}`,
		`{"decisions":[{"id":"p","action":"publish","status":"approved","source_revision":"r1","publication_status":"secret"}]}`,
		`{"decisions":[{"id":"p","action":"publish","status":"approved","source_revision":"r1","publication_status":"applied","job_receipt":"secret"}]}`,
	} {
		if _, err := memoryResult([]byte(body), history); err == nil {
			t.Fatal("accepted unsafe history")
		}
	}
}

func TestMemoryResultAcceptsLargestEscapedEvidence(t *testing.T) {
	digest := strings.Repeat("a", 64)
	value := map[string]any{"proposal": map[string]any{"id": "proposal", "digest": digest, "action": "correction",
		"source_id": "doc", "source_revision": "r1", "source_digest": digest, "audience": []string{"owner"},
		"proposed_text": strings.Repeat("\x01", 16383) + "x", "evidence": map[string]any{
			"before": strings.Repeat("\x01", 8191) + "x", "uncertainty": strings.Repeat("\x01", 1023) + "x", "complete": true}}}
	raw, err := json.Marshal(value)
	if err != nil || len(raw) <= 65536 || len(raw) > maxMemoryResponse {
		t.Fatalf("unexpected response size %d", len(raw))
	}
	if _, err := memoryResult(raw, memoryRequest{Operation: "review", ProposalID: "proposal"}); err != nil {
		t.Fatal(err)
	}
}

func TestMemoryResultRejectsUnknownDecision(t *testing.T) {
	for _, decision := range []string{"", "unknown", "approved"} {
		for _, status := range []string{"approved", "rejected", "unexpected"} {
			raw := []byte(`{"proposal":{"id":"proposal","status":"` + status + `"}}`)
			if _, err := memoryResult(raw, memoryRequest{Operation: "decide", ProposalID: "proposal", Decision: decision}); err == nil {
				t.Fatalf("accepted unknown decision %q with status %q", decision, status)
			}
		}
	}
	for _, test := range []struct{ decision, status string }{{"approve", "approved"}, {"reject", "rejected"}} {
		raw := []byte(`{"proposal":{"id":"proposal","status":"` + test.status + `"}}`)
		if _, err := memoryResult(raw, memoryRequest{Operation: "decide", ProposalID: "proposal", Decision: test.decision}); err != nil {
			t.Fatalf("valid decision %q rejected: %v", test.decision, err)
		}
	}
}

func TestMemoryResultProjectsOnlySafePublicationStatus(t *testing.T) {
	request := memoryRequest{Operation: "history"}
	for _, status := range []string{"held_for_writer", "held_for_recovery", "preview", "unknown", "applied", "not_applied"} {
		body := `{"decisions":[{"id":"p","action":"publish","status":"approved","source_revision":"r1","publication_status":"` + status + `"}]}`
		got, err := memoryResult([]byte(body), request)
		if err != nil || string(got) != body {
			t.Fatalf("publication status %q: %s, %v", status, got, err)
		}
	}
}

package httpedge

import (
	"bytes"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/fakoli/anvil-serving/connect/internal/browseridentity"
	"github.com/fakoli/anvil-serving/connect/internal/config"
	"github.com/fakoli/anvil-serving/connect/internal/session"
)

const memoryPath = dedicatedHomePath + "/memory"

// JSON can expand a single text byte to a six-byte Unicode escape. The
// request cap covers 16,384 text bytes and framing; the response additionally
// covers 8,192 before bytes, 1,024 uncertainty bytes and bounded metadata.
const maxMemoryBody = 128 * 1024
const maxMemoryResponse = 192 * 1024

var memoryID = regexp.MustCompile(`\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\z`)
var memoryDigest = regexp.MustCompile(`\A[0-9a-f]{64}\z`)

type memoryRequest struct {
	Operation      string `json:"operation"`
	ProposalID     string `json:"proposal_id,omitempty"`
	Decision       string `json:"decision,omitempty"`
	ExpectedDigest string `json:"expected_digest,omitempty"`
	ReviewedText   string `json:"reviewed_text,omitempty"`
}

type memorySummary struct {
	ID     string `json:"id"`
	Digest string `json:"digest"`
	Action string `json:"action"`
}
type memoryEvidence struct {
	Before      string `json:"before"`
	Uncertainty string `json:"uncertainty"`
	Complete    *bool  `json:"complete"`
}

type memoryReview struct {
	ID             string          `json:"id"`
	Digest         string          `json:"digest"`
	Action         string          `json:"action"`
	SourceID       string          `json:"source_id"`
	SourceRevision string          `json:"source_revision"`
	SourceDigest   string          `json:"source_digest"`
	Audience       []string        `json:"audience"`
	ProposedText   string          `json:"proposed_text"`
	Evidence       *memoryEvidence `json:"evidence"`
}
type memoryHistory struct {
	ID                string `json:"id"`
	Action            string `json:"action"`
	Status            string `json:"status"`
	SourceRevision    string `json:"source_revision"`
	PublicationStatus string `json:"publication_status,omitempty"`
}

type memoryDecision struct {
	ID     string `json:"id"`
	Status string `json:"status"`
}

func memoryCSRF(sessionID string) string {
	digest := sha256.Sum256([]byte("anvil-connect/memory\x00" + sessionID))
	return hex.EncodeToString(digest[:])
}

func validMemoryAction(action string) bool {
	return action == "correction" || action == "invalidate" || action == "restore" || action == "publish"
}

func validMemoryText(value string) bool {
	return utf8.ValidString(value) && len(value) <= 16384 && strings.TrimSpace(value) != ""
}

func memoryResult(raw []byte, request memoryRequest) ([]byte, error) {
	var result any
	switch request.Operation {
	case "list":
		var envelope struct {
			Proposals []memorySummary `json:"proposals"`
		}
		if config.Decode(bytes.NewReader(raw), &envelope) != nil || envelope.Proposals == nil || len(envelope.Proposals) > 50 {
			return nil, ErrBrowserConfiguration
		}
		for _, item := range envelope.Proposals {
			if !memoryID.MatchString(item.ID) || !memoryDigest.MatchString(item.Digest) || !validMemoryAction(item.Action) {
				return nil, ErrBrowserConfiguration
			}
		}
		result = envelope
	case "history":
		var envelope struct {
			Decisions []memoryHistory `json:"decisions"`
		}
		if config.Decode(bytes.NewReader(raw), &envelope) != nil || envelope.Decisions == nil || len(envelope.Decisions) > 50 {
			return nil, ErrBrowserConfiguration
		}
		for _, item := range envelope.Decisions {
			if !memoryID.MatchString(item.ID) || !validMemoryAction(item.Action) || !memoryID.MatchString(item.SourceRevision) || (item.Status != "approved" && item.Status != "rejected") {
				return nil, ErrBrowserConfiguration
			}
			if item.PublicationStatus != "" {
				if item.Action != "publish" || item.Status != "approved" {
					return nil, ErrBrowserConfiguration
				}
				switch item.PublicationStatus {
				case "held_for_writer", "held_for_recovery", "preview", "unknown", "applied", "not_applied":
				default:
					return nil, ErrBrowserConfiguration
				}
			}
		}
		result = envelope
	case "review":
		var envelope struct {
			Proposal memoryReview `json:"proposal"`
		}
		if config.Decode(bytes.NewReader(raw), &envelope) != nil {
			return nil, ErrBrowserConfiguration
		}
		item := envelope.Proposal
		if item.ID != request.ProposalID || !memoryDigest.MatchString(item.Digest) || !validMemoryAction(item.Action) ||
			!memoryID.MatchString(item.SourceID) || !memoryID.MatchString(item.SourceRevision) || !memoryDigest.MatchString(item.SourceDigest) ||
			!validMemoryText(item.ProposedText) || len(item.Audience) < 1 || len(item.Audience) > 32 ||
			item.Evidence == nil || item.Evidence.Complete == nil ||
			(*item.Evidence.Complete && item.Evidence.Before == "") ||
			(item.Evidence.Before != "" && (!validMemoryText(item.Evidence.Before) || len(item.Evidence.Before) > 8192)) ||
			(item.Evidence.Uncertainty != "" && (!validMemoryText(item.Evidence.Uncertainty) || len(item.Evidence.Uncertainty) > 1024)) {
			return nil, ErrBrowserConfiguration
		}
		seen := map[string]bool{}
		for _, audience := range item.Audience {
			if !memoryID.MatchString(audience) || seen[audience] {
				return nil, ErrBrowserConfiguration
			}
			seen[audience] = true
		}
		result = envelope
	case "reconcile_publication":
		var envelope struct {
			Publication memoryDecision `json:"publication"`
		}
		if config.Decode(bytes.NewReader(raw), &envelope) != nil ||
			envelope.Publication.ID != request.ProposalID || envelope.Publication.Status != "applied" {
			return nil, ErrBrowserConfiguration
		}
		result = envelope
	case "decide":
		var envelope struct {
			Proposal memoryDecision `json:"proposal"`
		}
		if (request.Decision != "approve" && request.Decision != "reject") ||
			config.Decode(bytes.NewReader(raw), &envelope) != nil || envelope.Proposal.ID != request.ProposalID ||
			(request.Decision == "approve" && envelope.Proposal.Status != "approved") ||
			(request.Decision == "reject" && envelope.Proposal.Status != "rejected") {
			return nil, ErrBrowserConfiguration
		}
		result = envelope
	default:
		return nil, ErrBrowserConfiguration
	}
	return json.Marshal(result)
}

func (h *Home) memory(w http.ResponseWriter, r *http.Request, cookies browserCookies) {
	if h.router == nil {
		browserFailure(w, http.StatusNotFound)
		return
	}
	admitted, _, ok := h.admission(cookies.session)
	if !ok || !time.Now().Before(admitted.ExpiresAt) {
		browserFailure(w, http.StatusUnauthorized)
		return
	}
	operation := memoryRequest{Operation: "list"}
	if r.Method == http.MethodGet {
		if !homeRead(r) {
			browserFailure(w, http.StatusBadRequest)
			return
		}
	} else if r.Method == http.MethodPost {
		if !exactBrowserOrigin(r) || r.URL.RawQuery != "" || r.URL.ForceQuery || browserUpgrade(r) ||
			len(values(r.Header, "X-CSRF-Token")) != 1 || subtle.ConstantTimeCompare([]byte(r.Header.Get("X-CSRF-Token")), []byte(memoryCSRF(admitted.SessionID))) != 1 {
			browserFailure(w, http.StatusForbidden)
			return
		}
		if r.ContentLength < 2 || r.ContentLength > maxMemoryBody || len(values(r.Header, "Content-Type")) != 1 || r.Header.Get("Content-Type") != "application/json" {
			browserFailure(w, http.StatusBadRequest)
			return
		}
		controller := http.NewResponseController(w)
		_ = controller.SetReadDeadline(time.Now().Add(5 * time.Second))
		defer controller.SetReadDeadline(time.Time{})
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxMemoryBody))
		if err != nil || config.Decode(bytes.NewReader(body), &operation) != nil ||
			!(operation.Operation == "history" && exactMutationFields(body, "operation") ||
				memoryID.MatchString(operation.ProposalID) && ((operation.Operation == "review" || operation.Operation == "reconcile_publication") && exactMutationFields(body, "operation", "proposal_id") ||
					operation.Operation == "decide" && exactMutationFields(body, "operation", "proposal_id", "decision", "expected_digest", "reviewed_text") &&
						(operation.Decision == "approve" || operation.Decision == "reject") && memoryDigest.MatchString(operation.ExpectedDigest) && validMemoryText(operation.ReviewedText))) {
			browserFailure(w, http.StatusBadRequest)
			return
		}
	} else {
		browserFailure(w, http.StatusMethodNotAllowed)
		return
	}
	fence, err := h.router.authority.RouterFence(cookies.session, h.host)
	if err != nil {
		if errors.Is(err, session.ErrDenied) {
			browserFailure(w, 401)
		} else {
			browserFailure(w, 503)
		}
		return
	}
	if err = h.router.authority.CheckRouterPrincipal(admitted.Principal, admitted.PrincipalGeneration, fence); err != nil {
		if errors.Is(err, session.ErrDenied) {
			browserFailure(w, 401)
		} else {
			browserFailure(w, 503)
		}
		return
	}
	if current, _, valid := h.admission(cookies.session); !valid || !sameAdmission(current, admitted) || !time.Now().Before(admitted.ExpiresAt) {
		browserFailure(w, 401)
		return
	}
	body, err := json.Marshal(operation)
	if err != nil {
		browserFailure(w, 503)
		return
	}
	digest := sha256.Sum256(body)
	upstream, err := http.NewRequestWithContext(r.Context(), http.MethodPost,
		h.router.url+"/v1/connect/memory?body_sha256="+hex.EncodeToString(digest[:]), bytes.NewReader(body))
	if err != nil {
		browserFailure(w, 503)
		return
	}
	upstream.Host = h.host
	assertion, err := h.router.signer.SignMemory(admitted, upstream, fence)
	if err != nil {
		browserFailure(w, 503)
		return
	}
	upstream.Header.Set(browseridentity.Header, assertion)
	upstream.Header.Set("Content-Type", "application/json")
	if current, _, valid := h.admission(cookies.session); !valid || !sameAdmission(current, admitted) || !time.Now().Before(admitted.ExpiresAt) {
		browserFailure(w, 401)
		return
	}
	response, err := h.router.client.Do(upstream)
	if err != nil {
		browserFailure(w, 503)
		return
	}
	defer response.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(response.Body, maxMemoryResponse+1))
	if err != nil || len(raw) > maxMemoryResponse {
		browserFailure(w, 503)
		return
	}
	if current, _, valid := h.admission(cookies.session); !valid || !sameAdmission(current, admitted) || !time.Now().Before(admitted.ExpiresAt) {
		browserFailure(w, 401)
		return
	}
	newFence, err := h.router.authority.RouterFence(cookies.session, h.host)
	if errors.Is(err, session.ErrDenied) || err == nil && newFence != fence {
		browserFailure(w, 401)
		return
	}
	if err != nil {
		browserFailure(w, 503)
		return
	}
	if err = h.router.authority.CheckRouterPrincipal(admitted.Principal, admitted.PrincipalGeneration, fence); err != nil {
		if errors.Is(err, session.ErrDenied) {
			browserFailure(w, 401)
		} else {
			browserFailure(w, 503)
		}
		return
	}
	if current, _, valid := h.admission(cookies.session); !valid || !sameAdmission(current, admitted) || !time.Now().Before(admitted.ExpiresAt) {
		browserFailure(w, 401)
		return
	}
	if response.StatusCode != http.StatusOK {
		status := response.StatusCode
		if status != 400 && status != 403 && status != 409 && status != 429 {
			status = 503
		}
		browserFailure(w, status)
		return
	}
	projected, err := memoryResult(raw, operation)
	if err != nil {
		browserFailure(w, 503)
		return
	}
	if !time.Now().Before(admitted.ExpiresAt) {
		browserFailure(w, 401)
		return
	}
	h.headers(w)
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("X-CSRF-Token", memoryCSRF(admitted.SessionID))
	_, _ = w.Write(projected)
}

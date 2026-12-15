package browseridentity

import (
	"net/http"
	"strings"

	"github.com/fakoli/anvil-serving/connect/internal/config"
	"github.com/fakoli/anvil-serving/connect/internal/session"
)

// SignMemory binds the exact body digest to a member-only Home assertion.
func (s *Signer) SignMemory(admitted session.Admission, request *http.Request, fence string) (string, error) {
	const prefix = "/v1/connect/memory?body_sha256="
	if admitted.Resource != "_connect-home" || !lowerHex(fence, 32) || request == nil || request.URL == nil ||
		request.Method != http.MethodPost || request.Host != admitted.Host || !strings.HasPrefix(request.URL.RequestURI(), prefix) ||
		!lowerHex(strings.TrimPrefix(request.URL.RequestURI(), prefix), 32) {
		return "", ErrDenied
	}
	delegated := admitted
	delegated.Resource, delegated.Epoch, delegated.ApplicationRole = "router-keys", fence, "member"
	return s.Sign(delegated, config.Rule{ID: "router-keys", Host: admitted.Host, PathPrefix: "/v1/connect/memory", Methods: []string{"POST"}}, request)
}

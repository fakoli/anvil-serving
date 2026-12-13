package browseridentity

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/fakoli/anvil-serving/connect/internal/session"
)

func TestSignMemoryOnlySignsExactMemberTarget(t *testing.T) {
	secret := base64.RawURLEncoding.EncodeToString([]byte(strings.Repeat("s", 32)))
	signer, err := NewSigner(secret, "router-keys")
	if err != nil {
		t.Fatal(err)
	}
	admitted := session.Admission{Principal: "human:test", SessionID: strings.Repeat("1", 32), SessionGeneration: 1,
		PrincipalGeneration: 1, Epoch: strings.Repeat("e", 64), Resource: "_connect-home", Host: "home.example.test", ExpiresAt: time.Now().Add(time.Hour), ApplicationRole: "admin"}
	target := "http://127.0.0.1/v1/connect/memory?body_sha256=" + strings.Repeat("a", 64)
	req, _ := http.NewRequest("POST", target, nil)
	req.Host = admitted.Host
	token, err := signer.SignMemory(admitted, req, strings.Repeat("f", 64))
	if err != nil {
		t.Fatal(err)
	}
	payload, _ := base64.RawURLEncoding.DecodeString(strings.Split(token, ".")[1])
	var value map[string]any
	if json.Unmarshal(payload, &value) != nil || value["role"] != "member" || value["resource"] != "router-keys" {
		t.Fatal("member delegation required")
	}
	for _, bad := range []string{target + "&extra=1", strings.Replace(target, "body_sha256", "other", 1), strings.ToUpper(target)} {
		r, parseErr := http.NewRequest("POST", bad, nil)
		if parseErr == nil {
			r.Host = admitted.Host
			if _, err := signer.SignMemory(admitted, r, strings.Repeat("f", 64)); err == nil {
				t.Fatal("unexpected signed target")
			}
		}
	}
}

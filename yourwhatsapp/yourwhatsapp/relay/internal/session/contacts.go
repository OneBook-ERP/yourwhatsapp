package session

import (
	"context"
	"net/http"

	"yourwhatsapp/relay/internal/convert"
)

// ListContacts returns the phone-book names the device store holds for the
// account. It reads the local store only: nothing is requested from WhatsApp.
func (m *Manager) ListContacts(ctx context.Context, sessionID string) ([]convert.Contact, *SendError) {
	s := m.session(sessionID)
	if s == nil {
		return nil, &SendError{Code: CodeSessionUnavailable, HTTP: http.StatusConflict, Detail: "session is not running"}
	}
	entries, err := s.client.GetAllContacts(ctx)
	if err != nil {
		s.log.Warn("contacts not read", "error", err)
		return nil, &SendError{Code: CodeInternal, HTTP: http.StatusInternalServerError, Detail: "contacts could not be read"}
	}
	return convert.Contacts(entries, s.resolvePN), nil
}

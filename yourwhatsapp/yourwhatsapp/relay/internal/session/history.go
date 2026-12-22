package session

import (
	"context"
	"net/http"
	"time"

	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"

	"yourwhatsapp/relay/internal/convert"
	"yourwhatsapp/relay/internal/outbox"
)

// MaxHistoryCount is the most messages one request may ask for; WhatsApp
// recommends 50.
const MaxHistoryCount = 50

// HistoryRequest asks the phone for the messages just before one the caller
// already holds in a chat. The answer arrives later as history_message callbacks.
type HistoryRequest struct {
	SessionID string
	Number    string
	MessageID string
	FromMe    bool
	Timestamp time.Time
	Count     int
}

// RequestHistory sends the on-demand history request to the phone.
func (m *Manager) RequestHistory(ctx context.Context, req HistoryRequest) *SendError {
	number := onlyDigits(req.Number)
	if number == "" || req.MessageID == "" || req.Timestamp.IsZero() {
		return &SendError{Code: CodeBadRequest, HTTP: http.StatusBadRequest, Detail: "number, message_id and timestamp are required"}
	}
	count := min(max(req.Count, 1), MaxHistoryCount)
	s := m.session(req.SessionID)
	if s == nil {
		return &SendError{Code: CodeSessionUnavailable, HTTP: http.StatusConflict, Detail: "session is not running"}
	}
	if code, detail := s.sendBlocker(); code != "" {
		return blockedError(code, detail)
	}
	anchor := &types.MessageInfo{
		MessageSource: types.MessageSource{Chat: types.NewJID(number, types.DefaultUserServer), IsFromMe: req.FromMe},
		ID:            req.MessageID,
		Timestamp:     req.Timestamp,
	}
	ctx, cancel := context.WithTimeout(ctx, sendTimeout)
	defer cancel()
	if _, err := s.client.SendPeerMessage(ctx, s.client.BuildHistorySyncRequest(anchor, count)); err != nil {
		s.log.Warn("history request failed", "error", err)
		return &SendError{Code: CodeInternal, HTTP: http.StatusBadGateway, Detail: "history request was not sent"}
	}
	return nil
}

// onHistorySync forwards the messages of an on-demand answer. Other sync
// types are ignored, so a pairing preload never floods Frappe.
func (s *Session) onHistorySync(e *events.HistorySync) {
	if e.Data.GetSyncType() != waHistorySync.HistorySync_ON_DEMAND {
		return
	}
	for _, conversation := range e.Data.GetConversations() {
		chat, err := types.ParseJID(conversation.GetID())
		if err != nil || !convert.IsDirectChat(chat) {
			continue
		}
		for _, item := range conversation.GetMessages() {
			s.forwardHistoryMessage(chat, item.GetMessage())
		}
	}
}

func (s *Session) forwardHistoryMessage(chat types.JID, message *waWeb.WebMessageInfo) {
	evt, err := s.client.ParseWebMessage(chat, message)
	if err != nil {
		s.log.Warn("history message not parsed", "error", err)
		return
	}
	p, media, ok := convert.History(s.id, evt, s.resolvePN, s.ownIdentities()...)
	if !ok {
		return
	}
	if media != nil {
		s.attachMedia(&p.InboundPayload, media)
	}
	s.callback(outbox.MethodHistory, p)
}

// forwardOwnMessage stores a message typed on the phone itself as it happens.
// It goes the way old messages do (history_message): kept with its real time
// and de-duplicated by id, but with no notification and no reply logic.
func (s *Session) forwardOwnMessage(evt *events.Message) {
	p, media, ok := convert.History(s.id, evt, s.resolvePN, s.ownIdentities()...)
	if !ok {
		return
	}
	if media != nil {
		s.attachMedia(&p.InboundPayload, media)
	}
	s.callback(outbox.MethodHistory, p)
}

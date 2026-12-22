package convert

import (
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// HistoryPayload is the body of Frappe's api.history_message: one message
// recovered from the phone. FromNumber is the customer's number in both
// directions; FromMe says the account's own side sent it.
type HistoryPayload struct {
	InboundPayload
	FromMe    bool  `json:"from_me"`
	Timestamp int64 `json:"timestamp"`
}

// History converts a message from an on-demand history sync. Unlike Inbound
// it keeps messages sent from the account's own side.
func History(sessionID string, evt *events.Message, resolvePN func(types.JID) (types.JID, bool), own ...types.JID) (p HistoryPayload, media whatsmeow.DownloadableMessage, ok bool) {
	fromOwn := IsOwn(evt, own...)
	base, media, ok := convertDirect(sessionID, evt, resolvePN, fromOwn)
	if !ok {
		return p, nil, false
	}
	return HistoryPayload{InboundPayload: base, FromMe: fromOwn, Timestamp: evt.Info.Timestamp.Unix()}, media, true
}

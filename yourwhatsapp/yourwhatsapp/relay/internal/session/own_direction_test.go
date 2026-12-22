package session

import (
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"

	"yourwhatsapp/relay/internal/outbox"
)

const (
	ownLIDJID  = "555000111222333:5@lid"
	peerLIDJID = "777000111222333@lid"
)

// phoneTypedInLIDChat is a message the phone typed, reported by WhatsApp with
// IsFromMe false: only its sender gives it away.
func phoneTypedInLIDChat(id string, sender types.JID) *events.Message {
	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:         mustJID(peerLIDJID),
				Sender:       sender,
				RecipientAlt: types.NewJID(peerUser, types.DefaultUserServer),
			},
			ID:        id,
			Timestamp: time.Unix(1760000400, 0),
		},
		Message: &waE2E.Message{Conversation: proto.String("typed on the phone")},
	}
}

func TestAPhoneMessageReportedAsNotFromMeButSentByOurLIDIsHistoryNotInbound(t *testing.T) {
	h := newHarness(t)
	h.setup = func(fc *fakeClient) { fc.ownLID = mustJID(ownLIDJID) }
	fc := h.connected("A", testJID)
	fc.emit(phoneTypedInLIDChat("LIDOWN1", mustJID(ownLIDJID).ToNonAD()))

	got := h.callbacks(outbox.MethodHistory)
	if len(got) != 1 || got[0]["from_me"] != true || got[0]["message_id"] != "LIDOWN1" || got[0]["from_number"] != peerUser {
		t.Fatalf("history callbacks = %v", got)
	}
	if n := len(h.callbacks(outbox.MethodInbound)); n != 0 {
		t.Errorf("own message leaked %d times into inbound", n)
	}
}

func TestAPhoneMessageSentByOurPhoneJIDIsHistoryNotInbound(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	fc.emit(phoneTypedInLIDChat("PNOWN1", mustJID(testJID).ToNonAD()))

	if n := len(h.callbacks(outbox.MethodInbound)); n != 0 {
		t.Errorf("own message leaked %d times into inbound", n)
	}
	if got := h.callbacks(outbox.MethodHistory); len(got) != 1 || got[0]["from_me"] != true {
		t.Fatalf("history callbacks = %v", got)
	}
}

func TestACustomersLIDMessageStaysInbound(t *testing.T) {
	h := newHarness(t)
	h.setup = func(fc *fakeClient) { fc.ownLID = mustJID(ownLIDJID) }
	fc := h.connected("A", testJID)
	e := phoneTypedInLIDChat("CUST1", mustJID(peerLIDJID))
	e.Info.SenderAlt = types.NewJID(peerUser, types.DefaultUserServer)
	e.Info.RecipientAlt = types.EmptyJID
	fc.emit(e)

	in := h.callbacks(outbox.MethodInbound)
	if len(in) != 1 || in[0]["from_number"] != peerUser {
		t.Fatalf("inbound callbacks = %v", in)
	}
	if n := len(h.callbacks(outbox.MethodHistory)); n != 0 {
		t.Errorf("customer message stored as history %d times", n)
	}
}

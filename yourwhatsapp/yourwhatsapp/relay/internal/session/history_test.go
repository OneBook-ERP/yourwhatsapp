package session

import (
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"

	"yourwhatsapp/relay/internal/outbox"
)

func webText(id string, fromMe bool, text string, at uint64) *waHistorySync.HistorySyncMsg {
	return &waHistorySync.HistorySyncMsg{Message: &waWeb.WebMessageInfo{
		Key:              &waCommon.MessageKey{ID: proto.String(id), FromMe: proto.Bool(fromMe)},
		Message:          &waE2E.Message{Conversation: proto.String(text)},
		MessageTimestamp: proto.Uint64(at),
	}}
}

func historyEvent(kind waHistorySync.HistorySync_HistorySyncType, msgs ...*waHistorySync.HistorySyncMsg) *events.HistorySync {
	return &events.HistorySync{Data: &waHistorySync.HistorySync{
		SyncType:      kind.Enum(),
		Conversations: []*waHistorySync.Conversation{{ID: proto.String(peerJID), Messages: msgs}},
	}}
}

func TestRequestHistorySendsAnchorAndClampsCount(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	at := time.Unix(1760000000, 0)

	serr := h.m.RequestHistory(t.Context(), HistoryRequest{
		SessionID: "A", Number: "+" + peerUser, MessageID: "OLDEST", FromMe: true, Timestamp: at, Count: 500,
	})
	if serr != nil {
		t.Fatalf("RequestHistory = %+v", serr)
	}
	if len(fc.peerSent) != 1 || len(fc.anchors) != 1 {
		t.Fatalf("peer requests = %d, anchors = %d", len(fc.peerSent), len(fc.anchors))
	}
	a := fc.anchors[0]
	if a.Chat.User != peerUser || a.ID != "OLDEST" || !a.IsFromMe || !a.Timestamp.Equal(at) {
		t.Errorf("anchor = %+v", a)
	}
	if fc.anchorCount[0] != MaxHistoryCount {
		t.Errorf("count = %d, want clamp to %d", fc.anchorCount[0], MaxHistoryCount)
	}
}

func TestRequestHistoryRejections(t *testing.T) {
	h := newHarness(t)
	h.connected("A", testJID)
	at := time.Unix(1760000000, 0)

	if serr := h.m.RequestHistory(t.Context(), HistoryRequest{SessionID: "nope", Number: peerUser, MessageID: "X", Timestamp: at}); serr == nil || serr.Code != CodeSessionUnavailable {
		t.Errorf("unknown session = %+v", serr)
	}
	if serr := h.m.RequestHistory(t.Context(), HistoryRequest{SessionID: "A", Number: peerUser, Timestamp: at}); serr == nil || serr.Code != CodeBadRequest {
		t.Errorf("missing message id = %+v", serr)
	}
}

func TestOnDemandHistoryIsForwardedInBothDirections(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	fc.emit(historyEvent(waHistorySync.HistorySync_ON_DEMAND,
		webText("IN1", false, "10 kg bags please", 1760000100),
		webText("OUT1", true, "ok noted", 1760000200),
	))

	got := h.callbacks(outbox.MethodHistory)
	if len(got) != 2 {
		t.Fatalf("history callbacks = %v", got)
	}
	if got[0]["message_id"] != "IN1" || got[0]["from_me"] != false || got[0]["from_number"] != peerUser || got[0]["timestamp"] != float64(1760000100) {
		t.Errorf("incoming = %v", got[0])
	}
	if got[1]["message_id"] != "OUT1" || got[1]["from_me"] != true || got[1]["from_number"] != peerUser {
		t.Errorf("outgoing = %v", got[1])
	}
	if n := len(h.callbacks(outbox.MethodInbound)); n != 0 {
		t.Errorf("history leaked %d messages into inbound", n)
	}
}

func TestPairingPreloadIsIgnored(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	fc.emit(historyEvent(waHistorySync.HistorySync_INITIAL_BOOTSTRAP, webText("IN1", false, "hi", 1760000100)))
	if n := len(h.callbacks(outbox.MethodHistory)); n != 0 {
		t.Errorf("preload forwarded %d messages", n)
	}
}

func ownMessageEvent(id, text string) *events.Message {
	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{Chat: types.NewJID(peerUser, types.DefaultUserServer), IsFromMe: true},
			ID:            id,
			Timestamp:     time.Unix(1760000300, 0),
		},
		Message: &waE2E.Message{Conversation: proto.String(text)},
	}
}

func TestAMessageTypedOnThePhoneIsStoredAsHistoryNotAsInbound(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	fc.emit(ownMessageEvent("PHONE1", "typed on the phone"))

	got := h.callbacks(outbox.MethodHistory)
	if len(got) != 1 || got[0]["message_id"] != "PHONE1" || got[0]["from_me"] != true || got[0]["from_number"] != peerUser {
		t.Fatalf("history callbacks = %v", got)
	}
	if got[0]["timestamp"] != float64(1760000300) {
		t.Errorf("timestamp = %v", got[0]["timestamp"])
	}
	if n := len(h.callbacks(outbox.MethodInbound)); n != 0 {
		t.Errorf("own message leaked %d times into inbound", n)
	}
}

func TestAnOwnMessageInAGroupIsNotStored(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	evt := ownMessageEvent("GROUP1", "hello group")
	evt.Info.Chat = types.NewJID("123-456", types.GroupServer)
	fc.emit(evt)
	if n := len(h.callbacks(outbox.MethodHistory)); n != 0 {
		t.Errorf("group message forwarded %d times", n)
	}
}

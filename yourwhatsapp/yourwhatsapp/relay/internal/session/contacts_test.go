package session

import (
	"net/http"
	"testing"

	"go.mau.fi/whatsmeow/types"
)

func TestListContactsReadsTheDeviceStoreOnly(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	fc.contacts = map[types.JID]types.ContactInfo{
		types.NewJID("4570000001", types.DefaultUserServer): {Found: true, FullName: "Bo Jensen"},
	}
	got, serr := h.m.ListContacts(t.Context(), "A")
	if serr != nil || len(got) != 1 || got[0].Number != "4570000001" || got[0].Name != "Bo Jensen" {
		t.Fatalf("contacts = %+v, err = %+v", got, serr)
	}
	if fc.sentCount() != 0 || len(fc.peerSent) != 0 {
		t.Error("listing contacts must not send anything")
	}
}

func TestListContactsOfAnUnknownSessionIsRefused(t *testing.T) {
	h := newHarness(t)
	if _, serr := h.m.ListContacts(t.Context(), "nope"); serr == nil || serr.Code != CodeSessionUnavailable {
		t.Fatalf("err = %+v", serr)
	}
}

func TestListContactsReportsAStoreError(t *testing.T) {
	h := newHarness(t)
	fc := h.connected("A", testJID)
	fc.contactsErr = http.ErrAbortHandler
	if _, serr := h.m.ListContacts(t.Context(), "A"); serr == nil || serr.Code != CodeInternal {
		t.Fatalf("err = %+v", serr)
	}
}

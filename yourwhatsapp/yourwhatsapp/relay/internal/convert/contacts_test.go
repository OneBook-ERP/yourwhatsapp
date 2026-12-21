package convert

import (
	"testing"

	"go.mau.fi/whatsmeow/types"
)

func TestContactsListPhoneNumbersWithNamesSorted(t *testing.T) {
	got := Contacts(map[types.JID]types.ContactInfo{
		pn("4570000002"): {Found: true, FullName: "Anna Hansen", PushName: "Anna"},
		pn("4570000001"): {Found: true, FirstName: "Bo"},
	}, noResolve)
	if len(got) != 2 || got[0].Number != "4570000001" || got[0].Name != "Bo" || got[1].Name != "Anna Hansen" || got[1].PushName != "Anna" {
		t.Fatalf("contacts: %+v", got)
	}
}

func TestContactsDropGroupsUnnamedAndUnresolvedLIDs(t *testing.T) {
	got := Contacts(map[types.JID]types.ContactInfo{
		types.NewJID("123-456", types.GroupServer): {Found: true, FullName: "A group"},
		pn("4570000003"): {Found: true},
		lid("999"):       {Found: true, FullName: "No phone known"},
		pn("4570000004"): {Found: false, FullName: "Not found"},
	}, noResolve)
	if len(got) != 0 {
		t.Fatalf("expected nothing, got %+v", got)
	}
}

func TestContactsListALIDUnderItsPhoneNumberOnce(t *testing.T) {
	resolve := func(j types.JID) (types.JID, bool) { return pn("4570000005"), j.User == "777" }
	got := Contacts(map[types.JID]types.ContactInfo{
		lid("777"):       {Found: true, FullName: "Via LID"},
		pn("4570000005"): {Found: true, PushName: "push only"},
	}, resolve)
	if len(got) != 1 || got[0].Number != "4570000005" || got[0].Name != "Via LID" {
		t.Fatalf("contacts: %+v", got)
	}
}

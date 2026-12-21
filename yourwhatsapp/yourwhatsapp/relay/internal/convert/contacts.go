package convert

import (
	"sort"

	"go.mau.fi/whatsmeow/types"
)

// Contact is one phone-book entry of a linked number, keyed by phone number.
type Contact struct {
	Number       string `json:"number"`
	Name         string `json:"name"`
	PushName     string `json:"push_name"`
	BusinessName string `json:"business_name"`
}

// Contacts lists the phone numbers a device store knows names for. A LID is
// listed under its phone number when one is known and dropped otherwise, as
// are entries without any name. Each number appears once, sorted.
func Contacts(entries map[types.JID]types.ContactInfo, resolvePN func(types.JID) (types.JID, bool)) []Contact {
	byNumber := map[string]Contact{}
	for jid, info := range entries {
		number, ok := contactNumber(jid, resolvePN)
		if !ok || !info.Found {
			continue
		}
		contact := Contact{Number: number, Name: contactName(info), PushName: info.PushName, BusinessName: info.BusinessName}
		if contact.Name == "" && contact.PushName == "" && contact.BusinessName == "" {
			continue
		}
		if known, seen := byNumber[number]; !seen || known.Name == "" {
			byNumber[number] = contact
		}
	}
	list := make([]Contact, 0, len(byNumber))
	for _, contact := range byNumber {
		list = append(list, contact)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].Number < list[j].Number })
	return list
}

func contactNumber(jid types.JID, resolvePN func(types.JID) (types.JID, bool)) (string, bool) {
	switch jid.Server {
	case types.DefaultUserServer:
		return jid.User, jid.User != ""
	case types.HiddenUserServer:
		if pn, ok := resolvePN(jid); ok && pn.Server == types.DefaultUserServer {
			return pn.User, true
		}
	}
	return "", false
}

func contactName(info types.ContactInfo) string {
	if info.FullName != "" {
		return info.FullName
	}
	return info.FirstName
}

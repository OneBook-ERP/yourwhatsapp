// Package session runs one whatsmeow client per WhatsApp account: pairing,
// lifecycle events, inbound messages and the per-account send queue.
package session

import (
	"context"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waWeb"
	wastore "go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// WAClient is the subset of *whatsmeow.Client the relay uses.
type WAClient interface {
	Connect() error
	Disconnect()
	IsConnected() bool
	IsLoggedIn() bool
	Logout(ctx context.Context) error
	GetQRChannel(ctx context.Context) (<-chan whatsmeow.QRChannelItem, error)
	PairPhone(ctx context.Context, phone string, showPushNotification bool, clientType whatsmeow.PairClientType, clientDisplayName string) (string, error)
	IsOnWhatsApp(ctx context.Context, phones []string) ([]types.IsOnWhatsAppResponse, error)
	Upload(ctx context.Context, plaintext []byte, mediaType whatsmeow.MediaType) (whatsmeow.UploadResponse, error)
	GenerateMessageID() types.MessageID
	SendMessage(ctx context.Context, to types.JID, message *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error)
	BuildReaction(chat, sender types.JID, id types.MessageID, reaction string) *waE2E.Message
	SendChatPresence(ctx context.Context, jid types.JID, state types.ChatPresence, media types.ChatPresenceMedia) error
	Download(ctx context.Context, msg whatsmeow.DownloadableMessage) ([]byte, error)
	SetProxyAddress(addr string, opts ...whatsmeow.SetProxyOptions) error
	AddEventHandler(handler whatsmeow.EventHandler) uint32
	SendPeerMessage(ctx context.Context, message *waE2E.Message) (whatsmeow.SendResponse, error)
	BuildHistorySyncRequest(lastKnown *types.MessageInfo, count int) *waE2E.Message
	ParseWebMessage(chat types.JID, message *waWeb.WebMessageInfo) (*events.Message, error)
	OwnJID() types.JID
	// GetAllContacts reads the names already cached in the device store; it asks WhatsApp for nothing.
	GetAllContacts(ctx context.Context) (map[types.JID]types.ContactInfo, error)
	// OwnLID is the account's own LID, or EmptyJID when not yet known.
	OwnLID() types.JID
}

// ClientFactory builds a client for a device loaded from (or new to) the store.
type ClientFactory func(dev *wastore.Device) WAClient

// NewWhatsmeowClient is the production ClientFactory. whatsmeow's own logger
// is left as a no-op so nothing it logs can leak message content.
func NewWhatsmeowClient(dev *wastore.Device) WAClient {
	c := whatsmeow.NewClient(dev, nil)
	c.EnableAutoReconnect = true
	return &whatsmeowClient{Client: c}
}

type whatsmeowClient struct {
	*whatsmeow.Client
}

func (c *whatsmeowClient) OwnJID() types.JID {
	if id := c.Store.ID; id != nil {
		return *id
	}
	return types.EmptyJID
}

func (c *whatsmeowClient) OwnLID() types.JID { return c.Store.GetLID() }

func (c *whatsmeowClient) GetAllContacts(ctx context.Context) (map[types.JID]types.ContactInfo, error) {
	return c.Store.Contacts.GetAllContacts(ctx)
}

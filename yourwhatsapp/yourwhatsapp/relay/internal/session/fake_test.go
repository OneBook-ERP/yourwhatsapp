package session

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waWeb"
	wastore "go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"

	"yourwhatsapp/relay/internal/config"
	"yourwhatsapp/relay/internal/store"
)

// fakeReaction records one BuildReaction call.
type fakeReaction struct {
	chat, sender types.JID
	id, emoji    string
}

type fakeSent struct {
	to  types.JID
	msg *waE2E.Message
}

// fakeClient is an in-memory WAClient. Connect emits the first QR code when a
// QR channel is open, like whatsmeow does once the websocket is up.
type fakeClient struct {
	mu          sync.Mutex
	own         types.JID
	ownLID      types.JID
	connected   bool
	handlers    []whatsmeow.EventHandler
	qr          chan whatsmeow.QRChannelItem
	connects    int
	disconnects int
	logouts     int
	proxy       string
	registered  map[string]types.JID
	isOnCalls   []string
	sendErr     error
	generated   int
	sendIDs     []types.MessageID // the ID passed to every SendMessage call
	sent        []fakeSent
	reactions   []fakeReaction
	presences   []types.ChatPresence
	uploads     []whatsmeow.MediaType
	download    []byte
	anchors     []types.MessageInfo // every BuildHistorySyncRequest anchor
	anchorCount []int
	peerSent    []*waE2E.Message
	peerErr     error
	downloadErr error
	downloads   int
	pairPhone   string
	afterSend   func(id string)   // run on its own goroutine, like whatsmeow's handler queue
	connectErr  func(n int) error // n counts Connect calls from 1; non-nil fails that call
	contacts    map[types.JID]types.ContactInfo
	contactsErr error
}

func newFakeClient(dev *wastore.Device) *fakeClient {
	f := &fakeClient{registered: map[string]types.JID{}}
	if dev.ID != nil {
		f.own = *dev.ID
	}
	return f
}

func (f *fakeClient) Connect() error {
	f.mu.Lock()
	f.connects++
	if f.connectErr != nil {
		if err := f.connectErr(f.connects); err != nil {
			f.mu.Unlock()
			return err
		}
	}
	f.connected = true
	qr := f.qr
	f.mu.Unlock()
	if qr != nil {
		qr <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "2@fake-qr"}
	}
	return nil
}

func (f *fakeClient) Disconnect() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.disconnects++
	f.connected = false
}

func (f *fakeClient) IsConnected() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.connected
}

func (f *fakeClient) IsLoggedIn() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.connected && !f.own.IsEmpty()
}

func (f *fakeClient) Logout(context.Context) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.logouts++
	f.connected = false
	return nil
}

func (f *fakeClient) GetQRChannel(context.Context) (<-chan whatsmeow.QRChannelItem, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.qr = make(chan whatsmeow.QRChannelItem, 8)
	return f.qr, nil
}

func (f *fakeClient) PairPhone(_ context.Context, phone string, _ bool, _ whatsmeow.PairClientType, _ string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.pairPhone = phone
	return "ABCD-1234", nil
}

func (f *fakeClient) IsOnWhatsApp(_ context.Context, phones []string) ([]types.IsOnWhatsAppResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []types.IsOnWhatsAppResponse
	for _, p := range phones {
		f.isOnCalls = append(f.isOnCalls, p)
		jid, ok := f.registered[p]
		out = append(out, types.IsOnWhatsAppResponse{Query: p, JID: jid, IsIn: ok})
	}
	return out, nil
}

func (f *fakeClient) Upload(_ context.Context, _ []byte, mt whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.uploads = append(f.uploads, mt)
	return whatsmeow.UploadResponse{URL: "https://mmg.example/x", DirectPath: "/x"}, nil
}

func (f *fakeClient) GenerateMessageID() types.MessageID {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.generated++
	return fmt.Sprintf("WAID-%d", f.generated)
}

func (f *fakeClient) SendMessage(_ context.Context, to types.JID, msg *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
	f.mu.Lock()
	var id types.MessageID
	if len(extra) > 0 {
		id = extra[0].ID
	}
	f.sendIDs = append(f.sendIDs, id)
	if f.sendErr != nil {
		f.mu.Unlock()
		return whatsmeow.SendResponse{}, f.sendErr
	}
	f.sent = append(f.sent, fakeSent{to, msg})
	if id == "" {
		id = fmt.Sprintf("WAID-%d", len(f.sent))
	}
	hook := f.afterSend
	f.mu.Unlock()
	if hook != nil {
		done := make(chan struct{})
		go func() { hook(id); close(done) }()
		// Give the receipt a head start so an unordered implementation loses.
		select {
		case <-done:
		case <-time.After(20 * time.Millisecond):
		}
	}
	return whatsmeow.SendResponse{ID: id}, nil
}

func (f *fakeClient) BuildReaction(chat, sender types.JID, id types.MessageID, reaction string) *waE2E.Message {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.reactions = append(f.reactions, fakeReaction{chat, sender, id, reaction})
	return &waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{
		Key:  &waCommon.MessageKey{RemoteJID: proto.String(chat.String()), ID: proto.String(id)},
		Text: proto.String(reaction),
	}}
}

func (f *fakeClient) SendChatPresence(_ context.Context, _ types.JID, state types.ChatPresence, _ types.ChatPresenceMedia) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.presences = append(f.presences, state)
	return nil
}

func (f *fakeClient) Download(context.Context, whatsmeow.DownloadableMessage) ([]byte, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.downloads++
	return f.download, f.downloadErr
}

func (f *fakeClient) SetProxyAddress(addr string, _ ...whatsmeow.SetProxyOptions) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.proxy = addr
	return nil
}

func (f *fakeClient) AddEventHandler(h whatsmeow.EventHandler) uint32 {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.handlers = append(f.handlers, h)
	return uint32(len(f.handlers))
}

func (f *fakeClient) OwnJID() types.JID {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.own
}

func (f *fakeClient) OwnLID() types.JID {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.ownLID
}

// emit delivers an event to every handler synchronously.
func (f *fakeClient) emit(evt any) {
	f.mu.Lock()
	hs := append([]whatsmeow.EventHandler(nil), f.handlers...)
	f.mu.Unlock()
	for _, h := range hs {
		h(evt)
	}
}

func (f *fakeClient) sentCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.sent)
}

func (f *fakeClient) sentIDs() []types.MessageID {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]types.MessageID(nil), f.sendIDs...)
}

func (f *fakeClient) presenceCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.presences)
}

type callback struct {
	Method  string
	Payload map[string]any
}

type harness struct {
	t          *testing.T
	m          *Manager
	st         *store.Store
	setup      func(*fakeClient)
	enqueueErr func(n int) error // n counts enqueue calls from 1

	mu       sync.Mutex
	enqueueN int
	calls    []callback
	clients  []*fakeClient
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	h := &harness{t: t, st: st}
	enqueue := func(_ context.Context, method string, payload any) error {
		h.mu.Lock()
		hook, n := h.enqueueErr, h.enqueueN+1
		h.enqueueN = n
		h.mu.Unlock()
		if hook != nil {
			if err := hook(n); err != nil {
				return err
			}
		}
		b, err := json.Marshal(payload)
		if err != nil {
			return err
		}
		var p map[string]any
		if err := json.Unmarshal(b, &p); err != nil {
			return err
		}
		h.mu.Lock()
		defer h.mu.Unlock()
		h.calls = append(h.calls, callback{method, p})
		return nil
	}
	factory := func(dev *wastore.Device) WAClient {
		fc := newFakeClient(dev)
		if h.setup != nil {
			h.setup(fc)
		}
		h.mu.Lock()
		defer h.mu.Unlock()
		h.clients = append(h.clients, fc)
		return fc
	}
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	h.m = NewManager(st, enqueue, factory, config.Config{}, log)
	h.m.sleep = func(time.Duration) {}
	t.Cleanup(func() {
		h.m.Shutdown(context.Background())
		st.Close()
	})
	return h
}

func (h *harness) callbacks(method string) []map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []map[string]any
	for _, c := range h.calls {
		if c.Method == method {
			out = append(out, c.Payload)
		}
	}
	return out
}

func (h *harness) clientCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.clients)
}

func (h *harness) client(i int) *fakeClient {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.clients[i]
}

// waitFor polls cond for up to two seconds.
func (h *harness) waitFor(what string, cond func() bool) {
	h.t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			h.t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(2 * time.Millisecond)
	}
}

// pairedAccount creates an account row and a saved whatsmeow device for jid.
func (h *harness) pairedAccount(sessionID, jid string) {
	h.t.Helper()
	ctx := context.Background()
	id := mustJID(jid)
	dev := h.st.Container.NewDevice()
	dev.ID = &id
	dev.Account = &waAdv.ADVSignedDeviceIdentity{
		Details: []byte{}, AccountSignature: make([]byte, 64), AccountSignatureKey: make([]byte, 32), DeviceSignature: make([]byte, 64),
	}
	if err := h.st.Container.PutDevice(ctx, dev); err != nil {
		h.t.Fatal(err)
	}
	if err := h.st.UpsertAccount(ctx, sessionID); err != nil {
		h.t.Fatal(err)
	}
	if err := h.st.SetAccountJID(ctx, sessionID, jid); err != nil {
		h.t.Fatal(err)
	}
}

// connected starts a paired session and reports it connected; returns its client.
func (h *harness) connected(sessionID, jid string) *fakeClient {
	h.t.Helper()
	h.pairedAccount(sessionID, jid)
	if _, err := h.m.Start(context.Background(), sessionID, nil); err != nil {
		h.t.Fatal(err)
	}
	fc := h.client(h.clientCount() - 1)
	fc.emit(eventConnected())
	if st, _, _ := h.m.Status(sessionID); st != StatusConnected {
		h.t.Fatalf("status = %s, want connected", st)
	}
	return fc
}

func (h *harness) send(req SendRequest) *SendError {
	return h.m.Send(context.Background(), req)
}

func (h *harness) sendRow(localID string) *store.SendRecord {
	h.t.Helper()
	rec, err := h.st.GetSend(context.Background(), localID)
	if err != nil {
		h.t.Fatal(err)
	}
	return rec
}

var errFake = errors.New("fake failure")

func mustJID(s string) types.JID {
	jid, err := types.ParseJID(s)
	if err != nil {
		panic(err)
	}
	return jid
}

func (f *fakeClient) BuildHistorySyncRequest(last *types.MessageInfo, count int) *waE2E.Message {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.anchors = append(f.anchors, *last)
	f.anchorCount = append(f.anchorCount, count)
	return &waE2E.Message{}
}

func (f *fakeClient) SendPeerMessage(_ context.Context, msg *waE2E.Message) (whatsmeow.SendResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.peerErr != nil {
		return whatsmeow.SendResponse{}, f.peerErr
	}
	f.peerSent = append(f.peerSent, msg)
	return whatsmeow.SendResponse{}, nil
}

func (f *fakeClient) ParseWebMessage(chat types.JID, web *waWeb.WebMessageInfo) (*events.Message, error) {
	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{Chat: chat, Sender: chat, IsFromMe: web.GetKey().GetFromMe()},
			ID:            web.GetKey().GetID(),
			Timestamp:     time.Unix(int64(web.GetMessageTimestamp()), 0),
		},
		Message: web.GetMessage(),
	}, nil
}

func (f *fakeClient) GetAllContacts(context.Context) (map[types.JID]types.ContactInfo, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.contacts, f.contactsErr
}

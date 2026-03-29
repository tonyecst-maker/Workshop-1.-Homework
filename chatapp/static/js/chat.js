const bootstrap = window.chatBootstrap || {};
const activeChatType = bootstrap.activeChatType;
const activeChatId = bootstrap.activeChatId;
const messageList = document.getElementById('message-list');
const composerForm = document.getElementById('composer-form');
const replyBanner = document.getElementById('reply-banner');
const typingIndicator = document.getElementById('typing-indicator');
const replyInput = document.getElementById('reply_to_id');
const bodyInput = document.getElementById('composer-body');
const attachmentInput = document.getElementById('attachment-input');
const browserId = localStorage.getItem('classic-chat-browser') || crypto.randomUUID();
const tabId = crypto.randomUUID();
localStorage.setItem('classic-chat-browser', browserId);
let loadingOlder = false;
let typingTimer = null;
let typingActive = false;

function scrollToBottom(force = false) {
    if (!messageList) return;
    const nearBottom = messageList.scrollHeight - messageList.scrollTop - messageList.clientHeight < 80;
    if (force || nearBottom) messageList.scrollTop = messageList.scrollHeight;
}

function renderMessage(message) {
    const article = document.createElement('article');
    article.className = 'message-card';
    article.dataset.messageId = message.id;
    const reply = message.reply_to ? `<div class="reply-pill">Reply to ${message.reply_to.author}: ${message.reply_to.body}</div>` : '';
    const attachments = (message.attachments || []).map((item) => `<a href="${item.download_url}" class="attachment-item">${item.name}</a>`).join('');
    const actions = [
        `<button type="button" class="link-button reply-button" data-reply-id="${message.id}" data-reply-author="${message.author}" data-reply-body="${(message.body || '').replace(/"/g, '&quot;')}">Reply</button>`,
        message.can_edit ? `<button type="button" class="link-button edit-button" data-edit-id="${message.id}">Edit</button>` : '',
        message.can_delete ? `<button type="button" class="link-button delete-button" data-delete-id="${message.id}">Delete</button>` : ''
    ].join('');
    article.innerHTML = `<div class="message-meta"><strong>${message.author}</strong><span>${message.created_at}</span>${message.edited ? '<span class="muted">edited</span>' : ''}</div>${reply}<div class="message-body">${(message.body || '').replace(/</g, '&lt;')}</div>${attachments ? `<div class="attachment-list">${attachments}</div>` : ''}<div class="message-actions">${actions}</div>`;
    return article;
}

function setReply(id, author, body) {
    if (!replyBanner || !replyInput) return;
    replyInput.value = id;
    replyBanner.textContent = `Replying to ${author}: ${body}`;
    replyBanner.classList.remove('hidden');
}

function clearReply() {
    if (!replyBanner || !replyInput) return;
    replyInput.value = '';
    replyBanner.classList.add('hidden');
    replyBanner.textContent = '';
}

function renderTyping(users) {
    if (!typingIndicator) return;
    if (!users || users.length === 0) {
        typingIndicator.textContent = '';
        typingIndicator.classList.add('hidden');
        return;
    }
    const label = users.length === 1 ? `${users[0]} is typing...` : `${users.join(', ')} are typing...`;
    typingIndicator.textContent = label;
    typingIndicator.classList.remove('hidden');
}

function syncBadge(selector, count) {
    const badge = document.querySelector(selector);
    if (!badge) return;
    if (count && Number(count) > 0) {
        badge.textContent = count;
        badge.classList.remove('hidden');
    } else {
        badge.textContent = '';
        badge.classList.add('hidden');
    }
}

async function loadOlderMessages() {
    if (!messageList || loadingOlder || !activeChatId) return;
    loadingOlder = true;
    const first = messageList.firstElementChild;
    const before = first ? first.dataset.messageId : '';
    const response = await fetch(`/api/messages?chat_type=${activeChatType}&chat_id=${activeChatId}&before=${before}`);
    const data = await response.json();
    data.forEach((message) => messageList.prepend(renderMessage(message)));
    loadingOlder = false;
}

async function markRead() {
    if (!activeChatType || !activeChatId) return;
    await fetch('/api/chats/read', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ chat_type: activeChatType, chat_id: activeChatId }) });
}

if (messageList) {
    scrollToBottom(true);
    markRead();
    messageList.addEventListener('scroll', () => {
        if (messageList.scrollTop <= 10) loadOlderMessages();
    });
    messageList.addEventListener('click', async (event) => {
        const replyButton = event.target.closest('.reply-button');
        const editButton = event.target.closest('.edit-button');
        const deleteButton = event.target.closest('.delete-button');
        if (replyButton) setReply(replyButton.dataset.replyId, replyButton.dataset.replyAuthor, replyButton.dataset.replyBody);
        if (editButton) {
            const card = editButton.closest('.message-card');
            const current = card.querySelector('.message-body').textContent;
            const next = window.prompt('Edit message', current);
            if (next !== null) {
                await fetch(`/api/messages/${editButton.dataset.editId}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ body: next }) });
            }
        }
        if (deleteButton && window.confirm('Delete this message?')) {
            await fetch(`/api/messages/${deleteButton.dataset.deleteId}`, { method: 'DELETE' });
        }
    });
}

if (composerForm) {
    composerForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        const formData = new FormData(composerForm);
        const response = await fetch('/api/messages', { method: 'POST', body: formData });
        const data = await response.json();
        if (!response.ok) {
            window.alert(data.error || 'Could not send message.');
            return;
        }
        composerForm.reset();
        if (window.chatSocket && typingActive) {
            window.chatSocket.emit('typing:update', { chat_type: activeChatType, chat_id: activeChatId, is_typing: false });
            typingActive = false;
        }
        clearReply();
    });
    bodyInput?.addEventListener('input', () => {
        if (!window.chatSocket || !activeChatType || !activeChatId) return;
        const hasContent = bodyInput.value.trim().length > 0;
        if (hasContent && !typingActive) {
            window.chatSocket.emit('typing:update', { chat_type: activeChatType, chat_id: activeChatId, is_typing: true });
            typingActive = true;
        }
        if (!hasContent && typingActive) {
            window.chatSocket.emit('typing:update', { chat_type: activeChatType, chat_id: activeChatId, is_typing: false });
            typingActive = false;
        }
        clearTimeout(typingTimer);
        typingTimer = setTimeout(() => {
            if (window.chatSocket && typingActive) {
                window.chatSocket.emit('typing:update', { chat_type: activeChatType, chat_id: activeChatId, is_typing: false });
                typingActive = false;
            }
        }, 1800);
    });
    window.addEventListener('paste', (event) => {
        if (!attachmentInput || !event.clipboardData) return;
        const files = Array.from(event.clipboardData.files || []);
        if (!files.length) return;
        const transfer = new DataTransfer();
        files.forEach((file) => transfer.items.add(file));
        attachmentInput.files = transfer.files;
    });
}

if (replyBanner) {
    replyBanner.addEventListener('click', clearReply);
}

document.querySelectorAll('.modal-open').forEach((button) => {
    button.addEventListener('click', () => {
        const modal = document.getElementById(button.dataset.modal);
        if (modal?.showModal) modal.showModal();
    });
});
document.querySelectorAll('.modal-close').forEach((button) => {
    button.addEventListener('click', () => button.closest('dialog')?.close());
});

if (window.io) {
    const socket = io();
    window.chatSocket = socket;
    const heartbeat = (interaction = false) => {
        socket.emit('presence:heartbeat', { browser_id: browserId, tab_id: tabId, focused: document.hasFocus(), interaction });
    };
    socket.on('connect', () => heartbeat(true));
    ['click', 'keydown', 'focus'].forEach((name) => window.addEventListener(name, () => heartbeat(true), { passive: true }));
    window.addEventListener('blur', () => heartbeat(false));
    window.addEventListener('beforeunload', () => socket.emit('presence:disconnect_tab', { browser_id: browserId, tab_id: tabId }));
    setInterval(() => heartbeat(false), 15000);
    socket.on('message:new', ({ chat_type, chat_id, message }) => {
        if (chat_type === activeChatType && Number(chat_id) === Number(activeChatId) && messageList) {
            messageList.append(renderMessage(message));
            scrollToBottom();
            markRead();
        }
    });
    socket.on('message:update', ({ chat_type, chat_id, message }) => {
        if (chat_type !== activeChatType || Number(chat_id) !== Number(activeChatId)) return;
        const current = messageList?.querySelector(`[data-message-id="${message.id}"]`);
        if (current) current.replaceWith(renderMessage(message));
    });
    socket.on('message:delete', ({ chat_type, chat_id, message_id }) => {
        if (chat_type !== activeChatType || Number(chat_id) !== Number(activeChatId)) return;
        messageList?.querySelector(`[data-message-id="${message_id}"]`)?.remove();
    });
    socket.on('presence:update', ({ user_id, status }) => {
        document.querySelectorAll(`[data-user-id="${user_id}"]`).forEach((node) => {
            node.textContent = status;
            node.className = `presence presence-${status.toLowerCase()}`;
        });
    });
    socket.on('unread:update', ({ rooms, directs }) => {
        Object.entries(rooms || {}).forEach(([roomId, count]) => {
            syncBadge(`.room-unread[data-room-id="${roomId}"]`, count);
        });
        Object.entries(directs || {}).forEach(([directId, count]) => {
            syncBadge(`.direct-unread[data-direct-id="${directId}"]`, count);
        });
    });
    socket.on('typing:update', ({ chat_type, chat_id, users }) => {
        if (chat_type !== activeChatType || Number(chat_id) !== Number(activeChatId)) return;
        renderTyping(users);
    });
}

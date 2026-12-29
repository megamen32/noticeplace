self.addEventListener('push', event => {
  let message = {};
  try { message = event.data ? event.data.json() : {}; } catch {}
  const title = typeof message.title === 'string' ? message.title : 'Notice Place';
  const options = {
    body: typeof message.body === 'string' ? message.body : 'Новое уведомление',
    ...(typeof message.tag === 'string' ? {tag: message.tag} : {}),
    silent: message.state === 'resolved',
    icon: '/admin/push/192.png',
    data: typeof message.url === 'string' ? message.url : '/admin/'
  };
  event.waitUntil(self.registration.showNotification(title, options));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  let url;
  try { url = new URL(event.notification.data, self.location.origin); } catch { url = new URL('/admin/', self.location.origin); }
  if (url.origin === self.location.origin) event.waitUntil(clients.openWindow(url.href));
});

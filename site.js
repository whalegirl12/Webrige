const menu = document.querySelector('.menu');
const nav = document.querySelector('nav');
function setMenu(open) {
  nav.classList.toggle('open', open);
  menu.setAttribute('aria-expanded', String(open));
}
document.addEventListener('click', event => setMenu(menu.contains(event.target) && !nav.classList.contains('open')));
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && nav.classList.contains('open')) {
    setMenu(false);
    menu.focus();
  }
});

const chat = document.querySelector('#chat');
const hint = document.querySelector('.hint');
const examples = [
  {
    lines: Array.from(chat.children, item => [item.className, item.textContent]),
    hint: hint.textContent
  },
  {
    lines: [
      ['me photo', '📷  海湾美术馆 · 开放时间\n周二至周日 09:00–17:00'],
      ['me', '提取图片里的文字，周一能去吗？'],
      ['', '海湾美术馆，周二至周日 09:00–17:00 开放。'],
      ['', '周一不开放，换一天吧。']
    ],
    hint: 'Windows OCR 会读取当前会话收到的图片。'
  },
  {
    lines: [
      ['me', '@Webrige 明天骑行，早上 8 点在南门集合，帮我写个通知。'],
      ['', '明早 8 点南门集合，一起骑行！记得带好头盔和水。'],
      ['me', '@Webrige 改到北门，时间不变。'],
      ['', '明早 8 点北门集合，一起骑行！记得带好头盔和水。']
    ],
    hint: '群聊默认被 @ 时回复，沿用本群的上下文和权限。'
  }
];
const choices = document.querySelectorAll('.choices button');
function show(index) {
  const example = examples[index];
  choices.forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
  chat.replaceChildren(...example.lines.map(([style, text], i) => {
    const line = document.createElement('div');
    line.textContent = text;
    line.className = style + ' appear';
    line.style.setProperty('--i', i);
    return line;
  }));
  hint.textContent = example.hint;
}
choices.forEach((button, i) => button.addEventListener('click', () => show(i)));
document.querySelector('.secondary').addEventListener('click', () => show(0));

// Keep the verified static download if the release API is unavailable or packaging changes.
async function refreshRelease() {
  const repo = 'whalegirl12/Webrige';
  const response = await fetch('https://api.github.com/repos/' + repo + '/releases/latest', {
    credentials: 'omit', referrerPolicy: 'no-referrer', signal: AbortSignal.timeout(6000)
  });
  if (!response.ok) return;
  const {tag_name: tag, assets} = await response.json();
  if (!/^v\d+(\.\d+)+$/.test(tag)) return;
  const name = 'Webrige-' + tag.slice(1) + '-Setup-x64.exe';
  const installer = assets.find(file => file.name === name);
  if (!installer?.size) return;
  const root = 'https://github.com/' + repo + '/releases/';
  const url = root + 'download/' + tag + '/';
  document.querySelector('[data-download]').href = url + name;
  const release = document.querySelector('[data-release]');
  release.textContent = tag;
  release.href = root + 'tag/' + tag;
  document.querySelector('[data-size]').textContent = Math.round(installer.size / 1048576) + ' MB';
  const hash = document.querySelector('[data-hash]');
  hash.hidden = !assets.some(file => file.name === 'SHA256SUMS.txt');
  hash.href = url + 'SHA256SUMS.txt';
}
refreshRelease().catch(() => {});

// 서버나 터널이 죽었을 때 Cloudflare 오류 화면 대신 "점검 중" 페이지를 보여 주는 Worker.
// 평소에는 서버 응답을 그대로 넘긴다. API 응답은 앱이 처리하도록 건드리지 않는다.
const DOWN = new Set([502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530])

const PAGE = `<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta http-equiv="refresh" content="60">
<title>점검 중 · 타임코드</title>
<style>
  body { margin: 0; min-height: 100dvh; display: grid; place-items: center; background: #fff; color: #16171a;
    font-family: 'Pretendard Variable', Pretendard, system-ui, 'Apple SD Gothic Neo', 'Malgun Gothic', sans-serif; }
  main { padding: 24px; max-width: 320px; }
  h1 { margin: 0; font-size: 20px; letter-spacing: -0.01em; }
  p { margin: 12px 0 24px; font-size: 14px; line-height: 1.6; color: #5c5f66; }
  a { display: inline-block; padding: 10px 16px; border-radius: 6px; background: #1d2870; color: #fff;
    font-size: 14px; text-decoration: none; }
</style>
</head>
<body>
<main>
  <h1>지금은 점검 중이에요</h1>
  <p>잠시 뒤 다시 열어 주세요. 1분마다 자동으로 다시 확인해요. 급하면 교실에 붙은 시간표를 봐 주세요.</p>
  <a href="">다시 시도</a>
</main>
</body>
</html>`

function maintenancePage() {
  return new Response(PAGE, {
    status: 503,
    headers: {
      'content-type': 'text/html; charset=utf-8',
      'cache-control': 'no-store',
      'retry-after': '60',
    },
  })
}

export default {
  async fetch(request) {
    const isPage =
      request.method === 'GET' &&
      !new URL(request.url).pathname.startsWith('/api/') &&
      (request.headers.get('accept') || '').includes('text/html')
    if (!isPage) return fetch(request)
    try {
      const response = await fetch(request)
      return DOWN.has(response.status) ? maintenancePage() : response
    } catch {
      return maintenancePage()
    }
  },
}

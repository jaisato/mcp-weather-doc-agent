import httpx

BASE='http://localhost:8000'

def test_health():
    assert httpx.get(f'{BASE}/health').json()['ok'] is True

def test_weather():
    r=httpx.post(f'{BASE}/chat', json={'message':'tiempo en Madrid','location':'Madrid','days':1}, timeout=30)
    assert r.status_code == 200
    assert r.json()['intent'] == 'weather'

def test_doc_convert(tmp_path):
    p=tmp_path/'demo.html'; p.write_text('<h1>Hola</h1><p>MCP</p>')
    with p.open('rb') as f:
        r=httpx.post(f'{BASE}/documents/convert', files={'file':('demo.html', f, 'text/html')}, timeout=30)
    assert r.status_code == 200
    assert r.json()['download_url'].endswith('.md')

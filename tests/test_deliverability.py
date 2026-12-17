import datetime
from app.config import warmup_daily_cap, LEAD_EMAIL_FROM
from app.modules.sender import _plain_text

def test_warmup_cap(monkeypatch):
    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-12-17")
    assert warmup_daily_cap(datetime.date(2026,12,17)) == 5
    assert warmup_daily_cap(datetime.date(2026,12,24)) == 10
    assert warmup_daily_cap(datetime.date(2027,2,1)) == 20

def test_personal_sender_and_plain_text():
    assert LEAD_EMAIL_FROM.startswith("Pawel da ServiceApp <")
    text = _plain_text("<p>Olá <b>João</b></p><p>Pedido</p>")
    assert "Olá João" in text and "DESCADASTRAR" in text and "<" not in text

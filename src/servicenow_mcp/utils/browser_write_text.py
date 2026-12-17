"""Fixed user-facing wording for switching on browser writes on a read-only instance.

The three questions and the "unlocked" notice are relayed to the person by the
model. Left to paraphrase, each session phrased the same gate differently — one
said "unlocked", the next said nothing at all when the switch went up. These
lines are what the person reads, word for word, in their own language; the
model picks the line and must not reword it.

Languages are the ones the docs ship in (en, ko, ja, zh, es, hi).
"""

from typing import Dict, Tuple

LANGS: Tuple[str, ...] = ("en", "ko", "ja", "zh", "es", "hi")

QUESTIONS: Tuple[Dict[str, str], ...] = (
    {
        "en": (
            "Write test data on {alias} through the debug browser? Every Save / Submit / "
            "Order it presses creates or changes REAL records on {alias}. To go ahead, reply "
            'with "{alias}".'
        ),
        "ko": (
            "디버그 브라우저로 {alias}에 테스트 데이터를 쓸까요? 저장·제출·주문을 누를 때마다 "
            '{alias}의 실제 레코드가 만들어지거나 바뀝니다. 진행하려면 답에 "{alias}"를 넣어 '
            "주세요."
        ),
        "ja": (
            "デバッグブラウザで {alias} にテストデータを書き込みますか？ 保存・送信・注文を押すたびに "
            "{alias} の実際のレコードが作成または変更されます。進める場合は「{alias}」と返信して"
            "ください。"
        ),
        "zh": (
            "要通过调试浏览器在 {alias} 上写入测试数据吗？每次点击保存/提交/下单都会在 {alias} "
            "上创建或修改真实记录。如需继续，请回复“{alias}”。"
        ),
        "es": (
            "¿Escribir datos de prueba en {alias} con el navegador de depuración? Cada Guardar / "
            "Enviar / Pedir que pulse crea o cambia registros REALES en {alias}. Para continuar, "
            'responde "{alias}".'
        ),
        "hi": (
            "क्या डीबग ब्राउज़र से {alias} पर टेस्ट डेटा लिखें? हर Save / Submit / Order दबाने पर "
            '{alias} पर असली रिकॉर्ड बनते या बदलते हैं। आगे बढ़ने के लिए "{alias}" लिखकर जवाब दें।'
        ),
    },
    {
        "en": (
            "Second check: nothing undoes those records, and notifications, approvals and "
            "workflows on {alias} may reach real people. Still go ahead on {alias}? Reply "
            'with "{alias}".'
        ),
        "ko": (
            "두 번째 확인입니다. 이렇게 만든 레코드는 되돌릴 수 없고, {alias}의 알림·결재·"
            "워크플로가 실제 사람에게 갈 수 있습니다. 그래도 {alias}에서 진행할까요? 답에 "
            '"{alias}"를 넣어 주세요.'
        ),
        "ja": (
            "2回目の確認です。作成したレコードは元に戻せず、{alias} の通知・承認・ワークフローが"
            "実際の人に届く可能性があります。それでも {alias} で進めますか？「{alias}」と返信して"
            "ください。"
        ),
        "zh": (
            "第二次确认：这些记录无法撤销，{alias} 上的通知、审批和工作流可能会发给真实的人。"
            "仍要在 {alias} 上继续吗？请回复“{alias}”。"
        ),
        "es": (
            "Segunda comprobación: esos registros no se pueden deshacer, y las notificaciones, "
            "aprobaciones y flujos de {alias} pueden llegar a personas reales. ¿Seguir en "
            '{alias}? Responde "{alias}".'
        ),
        "hi": (
            "दूसरी पुष्टि: ये रिकॉर्ड वापस नहीं हो सकते, और {alias} की सूचनाएँ, अनुमोदन और वर्कफ़्लो "
            'असली लोगों तक पहुँच सकते हैं। फिर भी {alias} पर आगे बढ़ें? "{alias}" लिखकर जवाब दें।'
        ),
    },
    {
        "en": (
            "Last check: browser writes on {alias} stay ON until /mcp, and Save / Submit / "
            'Approve will not be asked about again. Switch them on now? Reply with "{alias}".'
        ),
        "ko": (
            "마지막 확인입니다. 지금 켜면 /mcp 전까지 {alias}의 브라우저 쓰기가 켜진 채로 "
            '유지되고, 저장·제출·승인을 더 묻지 않습니다. 지금 켤까요? 답에 "{alias}"를 넣어 '
            "주세요."
        ),
        "ja": (
            "最後の確認です。オンにすると /mcp まで {alias} のブラウザ書き込みが有効のままになり、"
            "保存・送信・承認を再確認しません。今オンにしますか？「{alias}」と返信してください。"
        ),
        "zh": (
            "最后确认：开启后，{alias} 的浏览器写入会一直保持开启直到 /mcp，保存/提交/审批不再"
            "询问。现在开启吗？请回复“{alias}”。"
        ),
        "es": (
            "Última comprobación: la escritura del navegador en {alias} queda ACTIVADA hasta "
            "/mcp y no se volverá a preguntar por Guardar / Enviar / Aprobar. ¿Activarla ahora? "
            'Responde "{alias}".'
        ),
        "hi": (
            "अंतिम पुष्टि: चालू करने पर /mcp तक {alias} पर ब्राउज़र लेखन चालू रहेगा, और Save / "
            'Submit / Approve के लिए दोबारा नहीं पूछा जाएगा। अभी चालू करें? "{alias}" लिखकर जवाब दें।'
        ),
    },
)

UNLOCKED: Dict[str, str] = {
    "en": (
        "Browser writes on the {alias} instance are temporarily unlocked (until /mcp). "
        "API writes stay blocked."
    ),
    "ko": (
        "{alias} 인스턴스의 브라우저 쓰기 옵션이 일시 해제되었습니다. /mcp 전까지 유지되며, "
        "API 쓰기는 계속 막혀 있습니다."
    ),
    "ja": (
        "{alias} インスタンスのブラウザ書き込みが一時的に解除されました。/mcp まで有効で、"
        "API 書き込みは引き続きブロックされます。"
    ),
    "zh": "{alias} 实例的浏览器写入已临时解锁，有效期至 /mcp；API 写入仍被禁止。",
    "es": (
        "La escritura del navegador en la instancia {alias} está desbloqueada temporalmente "
        "(hasta /mcp). La escritura por API sigue bloqueada."
    ),
    "hi": (
        "{alias} इंस्टेंस पर ब्राउज़र लेखन अस्थायी रूप से अनलॉक हो गया है (/mcp तक)। "
        "API लेखन अब भी बंद है।"
    ),
}

RELAY_RULE = (
    "Tell the user in their language, word for word from the matching line below "
    "(English if none matches). Do not paraphrase, shorten, or merge it with other text."
)


def localized(texts: Dict[str, str], alias: str) -> Dict[str, str]:
    """Every language's line with the alias filled in, in LANGS order."""
    return {lang: texts[lang].format(alias=alias) for lang in LANGS}


def as_lines(texts: Dict[str, str], alias: str) -> str:
    """One ``[lang] text`` line per language, for an error string."""
    return "\n".join(f"[{lang}] {text}" for lang, text in localized(texts, alias).items())

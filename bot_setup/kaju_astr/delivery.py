"""Per-event receipts for segmented AstrBot replies. Never retry a send here."""


from collections import Counter


def _parts(event, chain):
    for part in chain:
        if type(part).__name__ == "Node":
            sender = str(getattr(part, "uin", "") or "")
            if sender and sender == str(event.get_self_id()):
                yield from part.content or ()
        else:
            yield part


def observe_delivery(event):
    if event.get_extra("kaju_send_original") is not None:
        return
    send = event.send
    delivered = []

    async def observe(message, *args, **kwargs):
        components = tuple(getattr(message, "chain", ()) or ())
        result = await send(message, *args, **kwargs)
        delivered.extend(_parts(event, components))
        return result

    try:
        event.send = observe
    except (AttributeError, TypeError):
        return  # hosts with immutable events only expose the final chain
    event.set_extra("kaju_send_original", send)
    event.set_extra("kaju_delivered_parts", delivered)


def finish_delivery(event):
    original = event.get_extra("kaju_send_original")
    if original is not None:
        event.send = original
        event.set_extra("kaju_send_original", None)
    sent = event.get_extra("kaju_delivered_parts")
    if sent is None:
        sent = list(_parts(event, getattr(event.get_result(), "chain", None) or []))
    # TTS dual delivery carries the same words as both a caption and a Plain.
    plain = Counter(getattr(part, "text", "") for part in sent if type(part).__name__ == "Plain")
    lines = []
    for part in sent:
        line = part if isinstance(part, str) else getattr(part, "text", "")
        if not isinstance(line, str) or not line or type(part).__name__ == "Reply":
            continue
        if type(part).__name__ == "Record" and plain[line]:
            plain[line] -= 1
            continue
        lines.append(line)
    answer = "\n".join(lines).strip()
    if original is not None:
        event.set_extra("kaju_sent_text", answer)
    return answer

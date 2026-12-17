import asyncio
import time
from datetime import timedelta
from unittest import mock

from app.channels.telegram import client_router as cr
from app.config import settings
from app.core import llm_engine, pipeline
from app.core.timeutils import as_utc, now_utc
from app.db import repository as r
from tests.support import REAL_SLEEP, DBTestCase, FakeClient, agent, make_event, wait_until

SPEEDUP = 25  # "человеческие" паузы бота (склейка, непрочитано, чтение) в тестах идут в 25 раз быстрее


class RouterTestBase(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        cr.states.clear()
        self.notes: list[tuple[str, str | None]] = []
        self.generated: list[tuple[str, str]] = []
        self.gen_delay = 0.3
        self.fail_generation = False

        async def fast_sleep(seconds, *args, **kwargs):
            await REAL_SLEEP(seconds / SPEEDUP)

        self.extras: list[dict | None] = []
        self.turn_extra: dict = {}
        self.response_flags: dict = {}

        self.deliver = True  # результат "доставки" карточки владельцу; False имитирует сбой админ-бота

        async def fake_notify(text, *, kind="info", user_external_id=None, extra=None):
            self.notes.append((kind, user_external_id))
            self.extras.append(extra)
            return self.deliver

        async def fake_generate(external_id, channel, user_text, sender_phone=None, **kw):
            self.generated.append((external_id, user_text))
            await REAL_SLEEP(self.gen_delay)
            if self.fail_generation:
                raise RuntimeError("boom")
            return llm_engine.AgentTurn(response=agent(f"re:{user_text}", **self.response_flags),
                                        memory={}, **self.turn_extra)

        async def fake_typing(client, chat_id, reply_text, quick=False):
            await REAL_SLEEP(0.01)

        from app.channels.telegram import maintenance
        for target, value in [
            (maintenance, ("notify_owner", fake_notify)),
            (asyncio, ("sleep", fast_sleep)),
            (cr, ("notify_owner", fake_notify)),
            (pipeline, ("generate_agent_response", fake_generate)),
            (pipeline, ("notify_owner", fake_notify)),
            (pipeline, ("simulate_human_typing", fake_typing)),
        ]:
            patcher = mock.patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(pipeline, "QUICK_RETRY_SEC", 3600.0)       # быстрый повтор после сбоя в этих тестах не нужен
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in [("DEBOUNCE_SECONDS", 15.0), ("HUMAN_DELAY_MIN_SEC", 25), ("HUMAN_DELAY_MAX_SEC", 50)]:
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def settle(self, uid: int):
        def idle():
            state = cr.states[str(uid)]
            return (not state.task or state.task.done()) and not state.followup
        await wait_until(idle, timeout=15)

class RouterTests(RouterTestBase):
    async def test_single_message_gets_one_reply_and_is_recorded(self):
        client = FakeClient()
        await cr._handle_event(client, make_event(11, "Привет"))
        await self.settle(11)
        self.assertEqual(client.sent, ["re:Привет"])
        self.assertEqual(client.acks, 1)
        self.assertEqual((await r.get_conversation_state("11"))[0], 2)
        self.assertEqual(await r.get_pending_inbox("11"), [])

    async def test_message_during_generation_restarts_cycle_with_merged_text(self):
        client = FakeClient()
        await cr._handle_event(client, make_event(12, "первое"))
        await wait_until(lambda: self.generated)  # генерация первого цикла уже идёт
        await cr._handle_event(client, make_event(12, "второе"))
        await self.settle(12)
        self.assertEqual(client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) первое\n2) второе"])  # один ответ на всю пачку
        self.assertEqual((await r.get_conversation_state("12"))[0], 2)

    async def test_message_during_sending_is_not_lost(self):
        client = FakeClient(send_delay=0.6)
        self.gen_delay = 0.05
        await cr._handle_event(client, make_event(13, "а"))
        await wait_until(lambda: cr.states["13"].sending)  # точка невозврата пройдена
        await cr._handle_event(client, make_event(13, "б"))
        await self.settle(13)
        self.assertEqual(client.sent, ["re:а", "re:б"])
        self.assertEqual(await r.get_pending_inbox("13"), [])

    async def test_pause_set_during_wait_blocks_reply_but_keeps_history(self):
        client = FakeClient()
        await r.get_or_create_user("14", "telegram")
        await cr._handle_event(client, make_event(14, "до паузы"))
        await REAL_SLEEP(0.3)
        await r.pause_bot("14")
        await self.settle(14)
        self.assertEqual(client.sent, [])
        self.assertEqual((await r.get_conversation_state("14"))[0], 1)

        await cr._handle_event(client, make_event(14, "на паузе"))
        await REAL_SLEEP(0.2)
        self.assertEqual(client.sent, [])
        self.assertEqual((await r.get_conversation_state("14"))[0], 2)

    async def test_rate_limit_blocks_and_notifies_once(self):
        client = FakeClient()
        self.gen_delay = 0.01
        with mock.patch.object(settings, "RATE_LIMIT_PER_HOUR", 2):
            for text in ("1", "2", "3", "4"):
                await cr._handle_event(client, make_event(15, text))
        await self.settle(15)
        self.assertEqual([kind for kind, _ in self.notes].count("rate_limit"), 1)
        self.assertEqual(client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2"])

    async def test_stale_message_is_not_answered(self):
        client = FakeClient()
        await cr._handle_event(client, make_event(16, "давно", date=now_utc() - timedelta(days=3)))
        await REAL_SLEEP(0.2)
        self.assertEqual(client.sent, [])
        self.assertIn(("stale", "16"), self.notes)

    async def test_duplicate_delivery_is_ignored(self):
        client = FakeClient()
        event = make_event(17, "дубль")
        await cr._handle_event(client, event)
        await cr._handle_event(client, event)
        await self.settle(17)
        self.assertEqual(client.sent, ["re:дубль"])

    async def test_generation_failure_counts_attempt_and_notifies(self):
        client = FakeClient()
        self.fail_generation = True
        with self.assertLogs("app.core.pipeline", level="ERROR"):
            await cr._handle_event(client, make_event(18, "ломается"))
            await self.settle(18)
        self.assertEqual(client.sent, [])
        self.assertNotIn(("error", "18"), self.notes)                         # разовый сбой владельца не тревожит
        pending = await r.get_pending_inbox("18")
        self.assertEqual((len(pending), pending[0].attempts), (1, 1))
        kick = lambda uid: cr.kick_pending(client, uid)
        for _ in range(2):                                                    # фоновые повторы тоже падают: попытки исчерпаны
            with self.assertLogs("app.core.pipeline", level="ERROR"):
                await pipeline.retry_stalled_inbox(kick)
                await self.settle(18)
        self.assertIn(("error", "18"), self.notes)
        self.assertEqual(await r.get_pending_inbox("18"), [])                 # сообщение помечено failed

    async def test_recovery_after_restart(self):
        await r.add_inbox_message("19", 19, 5000, "до рестарта", now_utc())
        await r.add_inbox_message("20", 20, 5001, "древнее", now_utc() - timedelta(days=5))
        client = FakeClient()
        await cr.recover_pending_inbox(client)
        await self.settle(19)
        self.assertEqual(client.sent, ["re:до рестарта"])
        self.assertIn(("stale", "20"), self.notes)
        self.assertEqual(await r.get_pending_inbox("20"), [])

    async def test_message_after_wait_ceiling_does_not_cancel_cycle_and_is_not_lost(self):
        client = FakeClient()
        self.gen_delay = 0.4
        with mock.patch.object(settings, "WAIT_CEILING_SHORT_SEC", 0.3):
            await cr._handle_event(client, make_event(21, "раз"))
            await REAL_SLEEP(0.5)  # потолок исчерпан, цикл в генерации
            await cr._handle_event(client, make_event(21, "два"))
            await self.settle(21)
        joined = " | ".join(client.sent)
        self.assertIn("раз", joined)
        self.assertIn("два", joined)
        self.assertEqual(await r.get_pending_inbox("21"), [])


class Step6RouterTests(RouterTestBase):
    """Шаг 6: перехват диалога владельцем, окончание паузы, повтор после сбоя, запрос подтверждения личности."""


    async def test_owner_message_takes_over_dialog(self):
        client = FakeClient()
        await r.get_or_create_user("31", "telegram")
        await cr._handle_event(client, make_event(31, "вопрос клиента"))
        await REAL_SLEEP(0.1)  # бот ещё в фазе склейки
        await cr._handle_outgoing(client, make_event(31, "Это менеджер, отвечу сам"))
        await REAL_SLEEP(0.6)

        self.assertEqual(client.sent, [])                      # бот молчит
        user = await r.get_user("31")
        self.assertTrue(r.is_pause_active(user))
        self.assertAlmostEqual((as_utc(user.pause_until) - now_utc()).total_seconds(), 3600, delta=10)  # час от сообщения владельца
        self.assertIn(("takeover", "31"), self.notes)
        history = await r.get_history_for_prompt("31")
        self.assertEqual([(m["role"], m["content"]) for m in history],
                         [("user", "вопрос клиента"), ("assistant", "Это менеджер, отвечу сам")])
        self.assertEqual(await r.get_pending_inbox("31"), [])

    async def test_second_owner_message_does_not_notify_again(self):
        client = FakeClient()
        await r.get_or_create_user("32", "telegram")
        await cr._handle_outgoing(client, make_event(32, "первое"))
        await cr._handle_outgoing(client, make_event(32, "второе"))
        self.assertEqual([kind for kind, _ in self.notes].count("takeover"), 1)
        self.assertEqual(len(await r.get_history_for_prompt("32")), 2)

    async def test_owner_chat_with_non_client_is_ignored(self):
        await cr._handle_outgoing(FakeClient(), make_event(33, "привет, друг"))
        self.assertIsNone(await r.get_user("33"))
        self.assertEqual(self.notes, [])

    async def test_bots_own_message_is_not_a_takeover(self):
        client = FakeClient()
        await r.get_or_create_user("34", "telegram")
        event = make_event(34, "это написал бот")
        cr.bot_sent_ids.add(34, event.message.id)
        await cr._handle_outgoing(client, event)
        self.assertFalse(r.is_pause_active(await r.get_user("34")))

        cr.states["34"].last_bot_send_at = time.monotonic()      # событие о нашей отправке пришло раньше, чем мы узнали её id
        await cr._handle_outgoing(client, make_event(34, "ещё одно"))
        self.assertFalse(r.is_pause_active(await r.get_user("34")))

    async def test_real_reply_is_remembered_as_bots_own(self):
        client = FakeClient()
        await cr._handle_event(client, make_event(35, "привет"))
        await self.settle(35)
        self.assertEqual(len(client.sent), 1)
        self.assertFalse(r.is_pause_active(await r.get_user("35")))

    async def test_pause_expiry_notifies_and_bot_answers_again(self):
        client = FakeClient()
        await r.get_or_create_user("36", "telegram")
        await r.pause_bot("36", -1)                            # пауза уже кончилась
        await cr._handle_event(client, make_event(36, "вопрос"))  # бот отвечает, не дожидаясь фоновой проверки
        await self.settle(36)
        self.assertEqual(client.sent, ["re:вопрос"])

        from app.channels.telegram.maintenance import maintenance_tick
        await maintenance_tick(lambda uid: cr.kick_pending(client, uid))
        self.assertIn(("pause_expired", "36"), self.notes)
        self.assertFalse((await r.get_user("36")).is_bot_paused)

    async def test_resume_kicks_messages_left_in_queue(self):
        client = FakeClient()
        await r.get_or_create_user("37", "telegram")
        await r.add_inbox_message("37", 37, 7000, "ждал ответа", now_utc())
        await r.pause_bot("37", None)
        self.assertFalse(await cr.kick_pending(client, "37"))   # на паузе ничего не запускаем
        await r.resume_bot("37")
        self.assertTrue(await cr.kick_pending(client, "37"))
        await self.settle(37)
        self.assertEqual(client.sent, ["re:ждал ответа"])

    async def test_background_retry_answers_after_failure(self):
        from app.channels.telegram.maintenance import maintenance_tick
        client = FakeClient()
        self.fail_generation = True
        with self.assertLogs("app.core.pipeline", level="ERROR"):
            await cr._handle_event(client, make_event(38, "сбой"))
            await self.settle(38)
        self.assertEqual(client.sent, [])
        self.fail_generation = False
        await maintenance_tick(lambda uid: cr.kick_pending(client, uid))                          # сам, без нового сообщения клиента
        await self.settle(38)
        self.assertEqual(client.sent, ["re:сбой"])

    async def test_verification_request_sent_once(self):
        client = FakeClient()
        await r.get_or_create_user("39", "telegram")  # в реальном потоке клиента создаёт движок
        self.turn_extra = {"verification_phone": "555100200", "verification_name": "Александр Коваленко"}
        await cr._handle_event(client, make_event(39, "мой номер 555 100 200"))
        await self.settle(39)
        self.assertIn(("verification", "39"), self.notes)
        self.assertIn({"phone": "555100200"}, self.extras)
        self.assertEqual((await r.get_user("39")).verification_requested_phone, "555100200")

    async def test_escalation_pauses_only_when_enabled(self):
        client = FakeClient()
        self.response_flags = {"needs_human_escalation": True}
        await cr._handle_event(client, make_event(40, "позовите человека"))
        await self.settle(40)
        self.assertIn(("escalation", "40"), self.notes)
        self.assertFalse(r.is_pause_active(await r.get_user("40")))           # по умолчанию авто-пауза выключена

        with mock.patch.object(settings, "PAUSE_ON_ESCALATION", True):
            await r.get_or_create_user("41", "telegram")
            await cr._handle_event(client, make_event(41, "позовите человека"))
            await self.settle(41)
        user = await r.get_user("41")
        self.assertTrue(r.is_pause_active(user))
        self.assertIsNotNone(user.pause_until)                  # временная пауза с продлением, а не бессрочная

    async def test_replayed_old_outgoing_message_is_not_a_takeover(self):
        # После перезапуска catch_up может заново доставить старые ответы самого бота как "исходящие"
        client = FakeClient()
        await r.get_or_create_user("42", "telegram")
        old = make_event(42, "ответ бота из прошлого запуска", date=now_utc() - timedelta(minutes=10))
        await cr._handle_outgoing(client, old)
        self.assertFalse(r.is_pause_active(await r.get_user("42")))
        self.assertEqual(self.notes, [])
        self.assertEqual(await r.get_history_for_prompt("42"), [])

    async def test_one_failing_client_does_not_stop_background_retry(self):
        client = FakeClient()
        for uid in ("43", "44"):
            await r.get_or_create_user(uid, "telegram")
            await r.add_inbox_message(uid, int(uid), int(uid) * 100, f"вопрос {uid}", now_utc())
        real_kick = cr.kick_pending

        async def flaky(c, uid):
            if uid == "43":
                raise RuntimeError("boom")
            return await real_kick(c, uid)

        with mock.patch.object(cr, "kick_pending", flaky):
            with self.assertLogs("app.core.pipeline", level="ERROR"):
                started = await cr.retry_stalled_inbox(client)
        self.assertEqual(started, 1)
        await self.settle(44)
        self.assertEqual(client.sent, ["re:вопрос 44"])

    async def test_verification_request_repeats_if_card_was_not_delivered(self):
        client = FakeClient()
        await r.get_or_create_user("45", "telegram")
        self.turn_extra = {"verification_phone": "555100200", "verification_name": "Александр Коваленко"}
        self.deliver = False                                    # админ-бот недоступен: карточка потеряна
        await cr._handle_event(client, make_event(45, "мой номер 555 100 200"))
        await self.settle(45)
        self.assertIsNone((await r.get_user("45")).verification_requested_phone)

        self.deliver = True                                     # следующее сообщение клиента — запрос уходит снова
        await cr._handle_event(client, make_event(45, "ещё вопрос"))
        await self.settle(45)
        self.assertEqual((await r.get_user("45")).verification_requested_phone, "555100200")
        self.assertEqual([kind for kind, _ in self.notes].count("verification"), 2)

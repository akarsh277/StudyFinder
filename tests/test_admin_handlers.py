import os
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from telegram.ext import ConversationHandler

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["ALLOW_SQLITE_FALLBACK"] = "1"

from database.connection import Base  # noqa: E402
from database.models import Branch, Subject, Resource, User  # noqa: E402
from bot.states.conversation import ENTER_BRANCH_NAME  # noqa: E402
import bot.handlers.admin as admin_mod  # noqa: E402
import bot.handlers.analytics as analytics_mod  # noqa: E402
import bot.handlers.notifications as notif_mod  # noqa: E402


def _make_callback_update(user_id: int, data: str):
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, username="chief"),
        message=None,
        callback_query=query,
    )


def _make_message_update(user_id: int, text: str = ""):
    msg = MagicMock()
    msg.text = text
    msg.reply_text = AsyncMock()
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, username="chief"),
        message=msg,
        callback_query=None,
    )


class AdminHandlersRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=self.engine)

        with self.SessionLocal() as db:
            db.add(User(telegram_id=101, username="student1"))
            db.add(Branch(name="CSE", semesters="2-2,3-1"))
            subj = Subject(name="Data_Structures *Lab* & <Algo>", semester="CSE 2-2")
            db.add(subj)
            db.commit()
            db.refresh(subj)
            self.subj_id = subj.id
            db.add(
                Resource(
                    title="Unit_1 Notes",
                    semester="CSE 2-2",
                    subject_id=subj.id,
                    resource_type="NOTES",
                    file_id="file_123",
                    file_name="unit1.pdf",
                    uploaded_by=101,
                    status="APPROVED",
                )
            )
            db.commit()

        @contextmanager
        def _test_get_db():
            session = self.SessionLocal()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        self.db_patchers = [
            patch.object(admin_mod, "get_db", _test_get_db),
            patch.object(analytics_mod, "get_db", _test_get_db),
            patch.object(notif_mod, "get_db", _test_get_db),
            patch.object(admin_mod, "CHIEF_TELEGRAM_ID", 999),
            patch.object(analytics_mod, "CHIEF_TELEGRAM_ID", 999),
            patch.object(notif_mod, "CHIEF_TELEGRAM_ID", 999),
        ]
        for p in self.db_patchers:
            p.start()

    def tearDown(self):
        for p in self.db_patchers:
            p.stop()
        self.engine.dispose()

    async def test_admin_panel_and_unauthorized_callback(self):
        ctx = SimpleNamespace(args=[], user_data={})

        unauth_upd = _make_callback_update(123, "admin_panel")
        res = await admin_mod.admin_panel_command_handler(unauth_upd, ctx)
        self.assertEqual(res, ConversationHandler.END)
        unauth_upd.callback_query.answer.assert_awaited_once()

        upd = _make_message_update(999, "/admin")
        res = await admin_mod.admin_panel_command_handler(upd, ctx)
        self.assertEqual(res, ConversationHandler.END)
        upd.message.reply_text.assert_awaited_once()

    async def test_add_branch_via_admin_button_does_not_crash(self):
        upd = _make_callback_update(999, "admin_btn_addbranch")
        ctx = SimpleNamespace(args=[], user_data={})
        state = await admin_mod.add_branch_command_handler(upd, ctx)
        self.assertEqual(state, ENTER_BRANCH_NAME)
        upd.callback_query.answer.assert_awaited_once()
        upd.callback_query.edit_message_text.assert_awaited_once()
        self.assertEqual(upd.callback_query.edit_message_text.call_args.kwargs["parse_mode"], "HTML")

    async def test_view_subjects_via_admin_button_escapes_special_chars(self):
        upd = _make_callback_update(999, "admin_btn_viewsubj")
        ctx = SimpleNamespace(args=[], user_data={})
        await admin_mod.list_subjects_command_handler(upd, ctx)
        upd.callback_query.answer.assert_awaited_once()
        kwargs = upd.callback_query.edit_message_text.call_args.kwargs
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertIn("Data_Structures *Lab* &amp; &lt;Algo&gt;", kwargs["text"])
        self.assertIsNotNone(kwargs["reply_markup"])

    async def test_daily_digest_via_admin_button_and_broadcast_button(self):
        ctx = SimpleNamespace(args=[], user_data={}, bot=SimpleNamespace(send_message=AsyncMock()))

        preview_upd = _make_callback_update(999, "admin_btn_digest")
        await notif_mod.daily_digest_command_handler(preview_upd, ctx)
        preview_upd.callback_query.answer.assert_awaited_once()
        preview_upd.callback_query.edit_message_text.assert_awaited_once()
        text_arg = preview_upd.callback_query.edit_message_text.call_args.kwargs["text"]
        self.assertIn("Daily Resource Digest", text_arg)

        send_upd = _make_callback_update(999, "admin_btn_digest_send")
        await notif_mod.daily_digest_command_handler(send_upd, ctx)
        ctx.bot.send_message.assert_awaited_once()
        send_upd.callback_query.edit_message_text.assert_awaited_once()

    async def test_analytics_via_admin_button_includes_back_button(self):
        upd = _make_callback_update(999, "admin_btn_stats")
        ctx = SimpleNamespace(args=[], user_data={})
        await analytics_mod.analytics_handler(upd, ctx)
        upd.callback_query.answer.assert_awaited_once()
        kwargs = upd.callback_query.edit_message_text.call_args.kwargs
        self.assertIn("StudyFind Analytics Dashboard", kwargs["text"])
        self.assertIsNotNone(kwargs["reply_markup"])

    async def test_delete_flow_routes_to_delete_manage_not_access(self):
        ctx = SimpleNamespace(args=[], user_data={})

        # Step 1: /admin -> Manage / Delete Files
        upd_main = _make_callback_update(999, "delete_main")
        await admin_mod.delete_command_handler(upd_main, ctx)
        markup = upd_main.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, "admin_panel")

        # Step 2: Branch -> Semester -> Subject -> Type
        await admin_mod.delete_branch_callback(_make_callback_update(999, "delete_branch_CSE"), ctx)
        await admin_mod.delete_semester_callback(_make_callback_update(999, "delete_sem_CSE 2-2"), ctx)
        await admin_mod.delete_subject_callback(_make_callback_update(999, f"delete_subj_{self.subj_id}"), ctx)

        upd_type = _make_callback_update(999, "delete_type_NOTES")
        await admin_mod.delete_type_callback(upd_type, ctx)
        type_markup = upd_type.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        manage_row = [btn.callback_data for btn in type_markup.inline_keyboard[-2]]
        self.assertEqual(manage_row, ["delete_manage_rename", "delete_manage_delete"])

        # Step 3: Click Delete a File inside delete flow (must NOT need access_* user_data)
        upd_manage = _make_callback_update(999, "delete_manage_delete")
        await admin_mod.delete_manage_callback(upd_manage, ctx)
        manage_markup = upd_manage.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertTrue(manage_markup.inline_keyboard[0][0].callback_data.startswith("confirm_del_"))
        self.assertEqual(manage_markup.inline_keyboard[-1][0].callback_data, "delete_restore_view")

        # Step 4: Confirm delete cancel goes back to delete_restore_view
        res_id = int(manage_markup.inline_keyboard[0][0].callback_data.replace("confirm_del_", ""))
        upd_conf = _make_callback_update(999, f"confirm_del_{res_id}")
        await admin_mod.confirm_delete_callback(upd_conf, ctx)
        conf_markup = upd_conf.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertEqual(conf_markup.inline_keyboard[0][1].callback_data, "delete_restore_view")

        # Step 5: Restore view restores delete list
        upd_restore = _make_callback_update(999, "delete_restore_view")
        await admin_mod.delete_restore_view_callback(upd_restore, ctx)
        restore_markup = upd_restore.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertEqual(restore_markup.inline_keyboard[-2][0].callback_data, "delete_manage_rename")


if __name__ == "__main__":
    unittest.main()

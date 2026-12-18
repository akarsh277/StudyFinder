import html
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, ConversationHandler
from config import CHIEF_TELEGRAM_ID
from database.connection import get_db
from database.crud import (
    get_all_branches,
    get_branch_by_name,
    create_branch,
    add_semester_to_branch,
    create_subject,
    get_all_subjects,
    get_resource_by_id,
    update_resource_status,
    update_resource_title,
    delete_resource,
    get_subjects_by_semester,
    get_subject_by_id,
    get_approved_resources,
    get_approved_semester_pyqs,
)
from bot.states.conversation import (
    RENAME_TITLE,
    ENTER_BRANCH_NAME,
    SELECT_BRANCH_FOR_SEM,
    ENTER_SEM_NAME,
    SELECT_BRANCH_FOR_SUBJ,
    SELECT_SEM_FOR_SUBJ,
    ENTER_SUBJ_NAME,
)
from bot.keyboards.menus import (
    get_branches_keyboard,
    get_semesters_for_branch_keyboard,
    get_semester_keyboard,
    get_subjects_keyboard,
    get_resource_types_keyboard,
    get_resources_download_keyboard,
    get_resources_manage_keyboard,
    get_confirm_delete_keyboard,
    get_unavailable_keyboard,
)

logger = logging.getLogger(__name__)


def _is_chief(user) -> bool:
    """Return True if the Telegram user is the configured Chief admin."""
    return bool(user and CHIEF_TELEGRAM_ID != 0 and user.id == CHIEF_TELEGRAM_ID)


async def _reject_unauthorized(update: Update, text: str = "⛔ Unauthorized: Chief only.") -> None:
    """Reply or show alert for unauthorized access attempts on message or callback updates."""
    if update.callback_query:
        await update.callback_query.answer(text, show_alert=True)
    elif update.message:
        await update.message.reply_text(text)


async def _reply_or_edit(
    update: Update,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> None:
    """Reply to a command message or answer and edit the message for a callback query."""
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    elif update.message:
        await update.message.reply_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )


async def approve_resource_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle Chief clicking Approve on a submission."""
    query = update.callback_query
    user = update.effective_user

    if not user:
        return

    # Security check: Only Chief can approve
    if CHIEF_TELEGRAM_ID != 0 and user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⚠️ Unauthorized: Only the Chief can approve resources.", show_alert=True)
        return

    try:
        resource_id = int(query.data.replace("approve_", ""))
    except ValueError:
        await query.answer("Invalid resource ID.", show_alert=True)
        return

    try:
        with get_db() as db:
            resource = get_resource_by_id(db, resource_id)

            if not resource:
                await query.answer("Resource not found.", show_alert=True)
                return

            if resource.status != "PENDING":
                await query.answer(f"Resource already processed ({resource.status}).", show_alert=True)
                return

            # Update status to APPROVED
            update_resource_status(db, resource_id, "APPROVED")
            uploader_id = resource.uploaded_by
            title = resource.title
    except Exception as e:
        logger.error(f"Error approving resource {resource_id}: {e}")
        await query.answer("⚠️ Error updating resource status.", show_alert=True)
        return

    await query.answer("Resource approved successfully.")

    # Update caption/text for Chief to prevent re-clicks
    current_caption = query.message.caption or query.message.text or ""
    new_caption = f"{current_caption}\n\n✅ [APPROVED BY CHIEF]"
    try:
        if query.message.caption:
            await query.edit_message_caption(caption=new_caption, reply_markup=None)
        else:
            await query.edit_message_text(text=new_caption, reply_markup=None)
    except Exception as e:
        logger.warning(f"Could not update Chief message UI: {e}")

    # Notify uploader
    try:
        await context.bot.send_message(
            chat_id=uploader_id,
            text="✅ Your resource has been approved!\n\nIt is now available to other students."
        )
    except Exception as e:
        logger.error(f"Error sending approval notification to student {uploader_id}: {e}")


async def reject_resource_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle Chief clicking Reject on a submission."""
    query = update.callback_query
    user = update.effective_user

    if not user:
        return

    # Security check: Only Chief can reject
    if CHIEF_TELEGRAM_ID != 0 and user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⚠️ Unauthorized: Only the Chief can reject resources.", show_alert=True)
        return

    try:
        resource_id = int(query.data.replace("reject_", ""))
    except ValueError:
        await query.answer("Invalid resource ID.", show_alert=True)
        return

    try:
        with get_db() as db:
            resource = get_resource_by_id(db, resource_id)

            if not resource:
                await query.answer("Resource not found.", show_alert=True)
                return

            if resource.status != "PENDING":
                await query.answer(f"Resource already processed ({resource.status}).", show_alert=True)
                return

            # Update status to REJECTED
            update_resource_status(db, resource_id, "REJECTED")
            uploader_id = resource.uploaded_by
    except Exception as e:
        logger.error(f"Error rejecting resource {resource_id}: {e}")
        await query.answer("⚠️ Error updating resource status.", show_alert=True)
        return

    await query.answer("Resource rejected.")

    # Update caption/text for Chief to prevent re-clicks
    current_caption = query.message.caption or query.message.text or ""
    new_caption = f"{current_caption}\n\n❌ [REJECTED BY CHIEF]"
    try:
        if query.message.caption:
            await query.edit_message_caption(caption=new_caption, reply_markup=None)
        else:
            await query.edit_message_text(text=new_caption, reply_markup=None)
    except Exception as e:
        logger.warning(f"Could not update Chief message UI: {e}")

    # Notify uploader exact text required by spec
    try:
        await context.bot.send_message(
            chat_id=uploader_id,
            text="❌ Your resource was rejected by the Chief."
        )
    except Exception as e:
        logger.error(f"Error sending rejection notification to student {uploader_id}: {e}")


async def delete_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete command or admin button - prompt Chief to choose branch."""
    user = update.effective_user

    if not _is_chief(user):
        logger.warning(f"Unauthorized access attempt to /delete by user ID {user.id if user else 'Unknown'}")
        await _reject_unauthorized(update, "⛔ You are not authorized to manage or delete resources.")
        return

    try:
        with get_db() as db:
            branches = get_all_branches(db)
    except Exception as e:
        logger.error(f"Error fetching branches in delete_command_handler: {e}")
        branches = []

    text_msg = "🏛️ Select Branch to manage/delete resources:"
    back_cb = "admin_panel" if update.callback_query else "back_to_main"
    reply_markup = get_branches_keyboard(branches, prefix="delete_branch", back_callback=back_cb)
    await _reply_or_edit(update, text_msg, reply_markup=reply_markup)


async def delete_branch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle branch selection in /delete flow - prompt for semester."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    await query.answer()
    branch_name = query.data.replace("delete_branch_", "").strip()
    context.user_data["delete_branch"] = branch_name

    semesters = ["2-2", "3-1"]
    try:
        with get_db() as db:
            b_obj = get_branch_by_name(db, branch_name)
            if b_obj and b_obj.semesters:
                semesters = [s.strip() for s in b_obj.semesters.split(",") if s.strip()]
    except Exception as e:
        logger.warning(f"Could not load branch semesters for delete: {e}")

    await query.edit_message_text(
        text=f"🎓 Branch: {branch_name}\n\nSelect Semester to manage/delete resources:",
        reply_markup=get_semesters_for_branch_keyboard(
            branch=branch_name,
            semesters=semesters,
            prefix="delete_sem",
            back_callback="back_to_main"
        )
    )


async def delete_semester_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle semester selection in /delete flow."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    await query.answer()
    semester = query.data.replace("delete_sem_", "")
    context.user_data["delete_semester"] = semester

    branch = context.user_data.get("delete_branch")
    if not branch and " " in semester:
        branch = semester.rsplit(" ", 1)[0]
    back_cb = f"delete_branch_{branch}" if branch else "back_to_main"

    try:
        with get_db() as db:
            subjects = get_subjects_by_semester(db, semester)
    except Exception as e:
        logger.error(f"Error fetching subjects for delete flow: {e}")
        await query.edit_message_text("⚠️ Database error occurred.")
        return

    if not subjects:
        await query.edit_message_text(
            f"⚠️ No subjects registered for {semester} yet.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏪ Back", callback_data=back_cb)]]),
        )
        return

    await query.edit_message_text(
        text=f"📚 {semester} — Select Subject to delete resources from:",
        reply_markup=get_subjects_keyboard(subjects, prefix="delete_subj", back_callback=back_cb)
    )


async def delete_subject_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle subject selection in /delete flow."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    await query.answer()

    if query.data == "delete_subj_pyq_all":
        semester = context.user_data.get("delete_semester")
        if not semester:
            await query.edit_message_text("Session expired. Please start again with /delete.")
            return
        context.user_data["delete_is_pyq"] = True
        back_cb = f"delete_sem_{semester}"
        try:
            with get_db() as db:
                resources = get_approved_semester_pyqs(db, semester)
        except Exception as e:
            logger.error(f"Error querying PYQ resources for delete flow: {e}")
            await query.edit_message_text("⚠️ Database error occurred.")
            return

        if not resources:
            await query.edit_message_text(
                text="⚠️ No PYQ resources available in this section.",
                reply_markup=get_unavailable_keyboard(back_callback=back_cb)
            )
            return

        header_text = f"Manage {semester} PYQ Papers:\n\nUse Rename or Delete below:"
        await query.edit_message_text(
            text=header_text,
            reply_markup=get_resources_download_keyboard(
                resources, back_callback=back_cb, is_chief=True, manage_prefix="delete_manage"
            )
        )
        return

    try:
        subject_id = int(query.data.replace("delete_subj_", ""))
        context.user_data["delete_subject_id"] = subject_id
    except ValueError:
        await query.edit_message_text("Invalid subject selected.")
        return

    semester = context.user_data.get("delete_semester")
    back_cb = f"delete_sem_{semester}" if semester else "back_to_main"

    await query.edit_message_text(
        text="Select Resource Type:",
        reply_markup=get_resource_types_keyboard(prefix="delete_type", back_callback=back_cb)
    )


async def delete_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle resource type selection in /delete flow."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    await query.answer()
    resource_type = query.data.replace("delete_type_", "")
    context.user_data["delete_resource_type"] = resource_type
    context.user_data["delete_is_pyq"] = False
    semester = context.user_data.get("delete_semester")
    subject_id = context.user_data.get("delete_subject_id")

    if not semester or not subject_id:
        await query.edit_message_text("Session expired. Please start again with /delete.")
        return

    back_cb = f"delete_subj_{subject_id}"

    try:
        with get_db() as db:
            subject = get_subject_by_id(db, subject_id)
            subject_name = subject.name if subject else "Selected Subject"
            resources = get_approved_resources(db, semester, subject_id, resource_type)
    except Exception as e:
        logger.error(f"Error querying resources for delete flow: {e}")
        await query.edit_message_text("⚠️ Database error occurred.")
        return

    if not resources:
        await query.edit_message_text(
            text="⚠️ No resources available to delete in this section.",
            reply_markup=get_unavailable_keyboard(back_callback=back_cb)
        )
        return

    header_text = f"Manage Resources in {subject_name} {resource_type.capitalize()}:\n\nUse Rename or Delete below:"
    await query.edit_message_text(
        text=header_text,
        reply_markup=get_resources_download_keyboard(
            resources, back_callback=back_cb, is_chief=True, manage_prefix="delete_manage"
        )
    )


async def delete_manage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle Chief clicking '✏️ Rename a File' or '🗑️ Delete a File' inside /delete flow."""
    query = update.callback_query
    if not _is_chief(update.effective_user):
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    await query.answer()
    action = "rename" if "rename" in query.data else "delete"
    context.user_data["manage_origin"] = "delete"

    semester = context.user_data.get("delete_semester")
    is_pyq = context.user_data.get("delete_is_pyq", False)
    subject_id = context.user_data.get("delete_subject_id")
    resource_type = context.user_data.get("delete_resource_type")

    if not semester or (not is_pyq and (not subject_id or not resource_type)):
        await query.edit_message_text("Session expired. Please restart with /delete or /admin.")
        return

    try:
        with get_db() as db:
            if is_pyq:
                resources = get_approved_semester_pyqs(db, semester)
            else:
                resources = get_approved_resources(db, semester, subject_id, resource_type)
    except Exception as e:
        logger.error(f"Error querying resources in delete_manage_callback: {e}")
        await query.edit_message_text("⚠️ Database error occurred.")
        return

    if not resources:
        await query.edit_message_text("⚠️ No resources available to manage.")
        return

    action_icon = "✏️" if action == "rename" else "🗑️"
    await query.edit_message_text(
        text=f"{action_icon} Select a file to {action}:",
        reply_markup=get_resources_manage_keyboard(resources, action=action, back_callback="delete_restore_view"),
    )


async def delete_restore_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restore resource list view in /delete flow when cancelling rename/delete selection."""
    query = update.callback_query
    if not _is_chief(update.effective_user):
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    await query.answer()
    semester = context.user_data.get("delete_semester")
    is_pyq = context.user_data.get("delete_is_pyq", False)
    subject_id = context.user_data.get("delete_subject_id")
    resource_type = context.user_data.get("delete_resource_type")

    if not semester:
        await query.edit_message_text("Session expired. Please restart with /delete or /admin.")
        return

    try:
        with get_db() as db:
            if is_pyq:
                back_cb = f"delete_sem_{semester}"
                resources = get_approved_semester_pyqs(db, semester)
                header_text = f"Manage {semester} PYQ Papers:\n\nUse Rename or Delete below:"
            else:
                back_cb = f"delete_subj_{subject_id}" if subject_id else "delete_main"
                subject = get_subject_by_id(db, subject_id) if subject_id else None
                subject_name = subject.name if subject else "Selected Subject"
                resources = get_approved_resources(db, semester, subject_id, resource_type)
                header_text = f"Manage Resources in {subject_name} {resource_type.capitalize()}:\n\nUse Rename or Delete below:"
    except Exception as e:
        logger.error(f"Error restoring delete view: {e}")
        await query.edit_message_text("⚠️ Database error occurred.")
        return

    if not resources:
        await query.edit_message_text(
            text="⚠️ No resources available to manage.",
            reply_markup=get_unavailable_keyboard(back_callback=back_cb),
        )
        return

    await query.edit_message_text(
        text=header_text,
        reply_markup=get_resources_download_keyboard(
            resources, back_callback=back_cb, is_chief=True, manage_prefix="delete_manage"
        ),
    )


async def confirm_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Prompt Chief with confirmation dialog before deleting resource."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized: Only Chief can delete resources.", show_alert=True)
        return

    await query.answer()
    try:
        resource_id = int(query.data.replace("confirm_del_", ""))
    except ValueError:
        await query.answer("Invalid resource ID.", show_alert=True)
        return

    try:
        with get_db() as db:
            resource = get_resource_by_id(db, resource_id)
            if not resource:
                await query.edit_message_text("⚠️ Resource not found or already deleted.")
                return
            title = resource.title
            semester = resource.semester
            resource_type = resource.resource_type
    except Exception as e:
        logger.error(f"Error loading resource {resource_id} for delete confirmation: {e}")
        await query.edit_message_text("⚠️ Database error occurred.")
        return

    confirm_text = (
        f"⚠️ Confirm Resource Deletion\n\n"
        f"Title: {title}\n"
        f"Semester: {semester}\n"
        f"Type: {resource_type}\n\n"
        f"Are you sure you want to permanently delete this resource?"
    )

    cancel_cb = "delete_restore_view" if context.user_data.get("manage_origin") == "delete" else "access_restore_view"
    await query.edit_message_text(
        text=confirm_text,
        reply_markup=get_confirm_delete_keyboard(resource_id, back_callback=cancel_cb)
    )


async def execute_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Execute resource deletion after confirmation."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized: Only Chief can delete resources.", show_alert=True)
        return

    try:
        resource_id = int(query.data.replace("do_delete_", ""))
    except ValueError:
        await query.answer("Invalid resource ID.", show_alert=True)
        return

    try:
        with get_db() as db:
            resource = get_resource_by_id(db, resource_id)
            title = resource.title if resource else "Resource"
            success = delete_resource(db, resource_id)
    except Exception as e:
        logger.error(f"Error deleting resource {resource_id}: {e}")
        await query.answer("⚠️ Failed to delete resource.", show_alert=True)
        return

    if success:
        await query.answer("Resource deleted successfully.")
        await query.edit_message_text(
            text=f"✅ Resource '{title}' has been deleted successfully.\n\nType /start to return to the main menu."
        )
    else:
        await query.answer("Resource not found or already deleted.")
        await query.edit_message_text(
            text="⚠️ Resource was already deleted or not found.\n\nType /start to return to the main menu."
        )


async def rename_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle Chief clicking ✏️ to rename a resource."""
    query = update.callback_query
    user = update.effective_user

    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        await query.answer("⛔ Unauthorized: Only Chief can rename resources.", show_alert=True)
        return ConversationHandler.END

    await query.answer()

    try:
        resource_id = int(query.data.replace("rename_", ""))
    except ValueError:
        await query.answer("Invalid resource ID.", show_alert=True)
        return ConversationHandler.END

    try:
        with get_db() as db:
            resource = get_resource_by_id(db, resource_id)
            if not resource:
                await query.edit_message_text("⚠️ Resource not found.")
                return ConversationHandler.END
            current_title = resource.title
    except Exception as e:
        logger.error(f"Error loading resource {resource_id} for rename: {e}")
        await query.edit_message_text("⚠️ Database error occurred.")
        return ConversationHandler.END

    context.user_data["rename_resource_id"] = resource_id

    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel_rename")]
    ])

    await query.edit_message_text(
        text=(
            f"✏️ Rename Resource\n\n"
            f"Current title: {current_title}\n\n"
            f"Please enter the new title for this resource in text:"
        ),
        reply_markup=cancel_markup
    )
    return RENAME_TITLE


async def rename_title_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle entry of new title for the resource."""
    user = update.effective_user
    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        return ConversationHandler.END

    new_title = update.message.text.strip()
    if not new_title:
        await update.message.reply_text("Title cannot be empty. Please enter a valid title:")
        return RENAME_TITLE

    resource_id = context.user_data.get("rename_resource_id")
    if not resource_id:
        await update.message.reply_text("Session expired. Please start again with /start.")
        return ConversationHandler.END

    try:
        with get_db() as db:
            updated = update_resource_title(db, resource_id, new_title)
            if not updated:
                await update.message.reply_text("⚠️ Resource not found or already deleted.")
                return ConversationHandler.END
    except Exception as e:
        logger.error(f"Error updating title for resource {resource_id}: {e}")
        await update.message.reply_text("⚠️ Database error occurred while renaming.")
        return ConversationHandler.END

    context.user_data.pop("rename_resource_id", None)
    await update.message.reply_text(
        f"✅ Resource renamed successfully to:\n\"{new_title}\"\n\nType /start to return to the main menu."
    )
    return ConversationHandler.END


async def cancel_rename_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle cancelling resource rename."""
    context.user_data.pop("rename_resource_id", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            "Rename cancelled.\n\nType /start to return to the main menu."
        )
    elif update.message:
        await update.message.reply_text(
            "Rename cancelled.\n\nType /start to return to the main menu."
        )
    return ConversationHandler.END


async def add_branch_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Allow Chief to add a new engineering branch via Telegram."""
    user = update.effective_user
    if not _is_chief(user):
        await _reject_unauthorized(update, "⛔ Unauthorized: Only the Chief can add new branches.")
        return ConversationHandler.END

    args = context.args or []
    if args:
        # One-line format: /addbranch ECE or /addbranch ECE 2-2,3-1
        branch_name = args[0].strip().upper()
        semesters = args[1].strip() if len(args) > 1 else "2-2,3-1"
        try:
            with get_db() as db:
                existing = get_branch_by_name(db, branch_name)
                if existing:
                    await update.message.reply_text(f"⚠️ Branch '{branch_name}' already exists.")
                    return ConversationHandler.END
                create_branch(db, name=branch_name, semesters=semesters)
            await update.message.reply_text(
                f"✅ Branch <b>{html.escape(branch_name)}</b> added successfully!\n"
                f"Available semesters: {html.escape(semesters)}\n\n"
                f"Students can now select it in the bot menu.",
                parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Error adding branch {branch_name}: {e}")
            await update.message.reply_text(f"⚠️ Database error adding branch: {e}")
        return ConversationHandler.END

    # Interactive prompt if no args provided (supports /addbranch and admin_btn_addbranch)
    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_branch")]
    ])
    await _reply_or_edit(
        update,
        "🏛️ <b>Add New Branch (Chief Only)</b>\n\n"
        "Please reply with the branch name (e.g. <code>ECE</code>, <code>IT</code>, <code>MECH</code>, <code>AIDS</code>):\n\n"
        "Or tap Cancel below to abort.",
        reply_markup=cancel_markup,
        parse_mode="HTML",
    )
    return ENTER_BRANCH_NAME


async def add_branch_name_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input for new branch name."""
    user = update.effective_user
    if not user or CHIEF_TELEGRAM_ID == 0 or user.id != CHIEF_TELEGRAM_ID:
        return ConversationHandler.END

    text = update.message.text.strip()
    if not text:
        await update.message.reply_text("Branch name cannot be empty. Please enter a valid name:")
        return ENTER_BRANCH_NAME

    parts = text.split(maxsplit=1)
    branch_name = parts[0].strip().upper()
    semesters = parts[1].strip() if len(parts) > 1 else "2-2,3-1"

    try:
        with get_db() as db:
            existing = get_branch_by_name(db, branch_name)
            if existing:
                await update.message.reply_text(f"⚠️ Branch '{branch_name}' already exists.\n\nType /start to return.")
                return ConversationHandler.END
            create_branch(db, name=branch_name, semesters=semesters)
        await update.message.reply_text(
            f"✅ Branch <b>{html.escape(branch_name)}</b> added successfully!\n"
            f"Available semesters: {html.escape(semesters)}\n\n"
            f"Students can now select it in the bot menu.\nType /start or /admin to return to menu.",
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error(f"Error creating branch: {e}")
        await update.message.reply_text(f"⚠️ Database error creating branch: {e}")
    return ConversationHandler.END


async def cancel_add_branch_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle cancelling add branch flow."""
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text("Add branch cancelled.\n\nType /start to return.")
    elif update.message:
        await update.message.reply_text("Add branch cancelled.\n\nType /start to return.")
    return ConversationHandler.END


async def list_branches_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List all configured branches."""
    user = update.effective_user
    if not _is_chief(user):
        await _reject_unauthorized(update, "⛔ Unauthorized: Chief only.")
        return

    try:
        with get_db() as db:
            branches = get_all_branches(db)
        if not branches:
            await _reply_or_edit(update, "No branches found in database.")
            return

        lines = ["🏛️ <b>Configured Engineering Branches:</b>", ""]
        for idx, b in enumerate(branches, 1):
            lines.append(f"{idx}. <b>{html.escape(b.name)}</b> (Semesters: {html.escape(b.semesters or '')})")
        lines.append("")
        lines.append("To add a new branch, use: <code>/addbranch &lt;name&gt;</code>")
        lines.append("To add a semester, use: <code>/addsem &lt;branch&gt; &lt;sem&gt;</code>")
        lines.append("To add a subject, use: <code>/addsubject &lt;branch&gt; &lt;sem&gt; &lt;subject&gt;</code>")
        await _reply_or_edit(update, "\n".join(lines), parse_mode="HTML")
    except Exception as e:
        logger.error(f"Error listing branches: {e}")
        await _reply_or_edit(update, f"⚠️ Error retrieving branches: {e}")


async def admin_panel_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Display interactive Chief control panel with action buttons."""
    user = update.effective_user
    if not _is_chief(user):
        await _reject_unauthorized(update, "⛔ Unauthorized: Chief only.")
        return ConversationHandler.END

    keyboard = [
        [
            InlineKeyboardButton("🏛️ Add Branch", callback_data="admin_btn_addbranch"),
            InlineKeyboardButton("🎓 Add Semester", callback_data="admin_btn_addsem"),
        ],
        [
            InlineKeyboardButton("📖 Add Subject", callback_data="admin_btn_addsubj"),
            InlineKeyboardButton("📚 View Subjects", callback_data="admin_btn_viewsubj"),
        ],
        [
            InlineKeyboardButton("🗑️ Manage / Delete Files", callback_data="delete_main"),
            InlineKeyboardButton("📢 Daily Digest", callback_data="admin_btn_digest"),
        ],
        [
            InlineKeyboardButton("📊 30-Day Analytics", callback_data="admin_btn_stats"),
            InlineKeyboardButton("🏠 Main Menu", callback_data="back_to_main"),
        ]
    ]

    text = (
        "🛠️ <b>Chief Control Center</b>\n\n"
        "Manage branches, semesters, subjects, and resources directly without touching code:"
    )
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")
    return ConversationHandler.END


# --- Add Semester Handlers ---
async def add_sem_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Add a semester to a branch (e.g. /addsem CSE 3-2 or interactive)."""
    user = update.effective_user
    if not _is_chief(user):
        await _reject_unauthorized(update, "⛔ Unauthorized: Chief only.")
        return ConversationHandler.END

    args = context.args or []
    if len(args) >= 2:
        branch_name = args[0].strip().upper()
        sem_code = args[1].strip()
        try:
            with get_db() as db:
                b = add_semester_to_branch(db, branch_name, sem_code)
                if not b:
                    await update.message.reply_text(f"⚠️ Branch '{branch_name}' not found. Add it first with /addbranch {branch_name}")
                    return ConversationHandler.END
            await update.message.reply_text(
                f"✅ Semester <b>{html.escape(sem_code)}</b> added to branch <b>{html.escape(branch_name)}</b>!\n\n"
                f"Active semesters: {html.escape(b.semesters or '')}\nStudents can now select it.",
                parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Error adding semester: {e}")
            await update.message.reply_text(f"⚠️ Error: {e}")
        return ConversationHandler.END

    # Interactive flow
    try:
        with get_db() as db:
            branches = get_all_branches(db)
    except Exception:
        branches = []

    if not branches:
        await _reply_or_edit(update, "⚠️ No branches found. Please add a branch first with /addbranch")
        return ConversationHandler.END

    keyboard = []
    row = []
    for b in branches:
        row.append(InlineKeyboardButton(f"🏛️ {b.name}", callback_data=f"addsem_br_{b.name}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_sem")])

    text = "🎓 <b>Add Semester (Chief Only)</b>\n\nSelect which branch to add a semester to:"
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")
    return SELECT_BRANCH_FOR_SEM


async def add_sem_branch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle branch selection in add semester flow."""
    query = update.callback_query
    if not _is_chief(update.effective_user):
        await query.answer("⛔ Unauthorized: Chief only.", show_alert=True)
        return ConversationHandler.END
    await query.answer()

    branch_name = query.data.replace("addsem_br_", "").strip()
    context.user_data["addsem_branch"] = branch_name

    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_sem")]
    ])
    await query.edit_message_text(
        f"🎓 Branch: <b>{html.escape(branch_name)}</b>\n\n"
        f"Please reply with the semester code to add (e.g. <code>1-1</code>, <code>1-2</code>, <code>2-1</code>, <code>2-2</code>, <code>3-1</code>, <code>3-2</code>, <code>4-1</code>, <code>4-2</code>):",
        reply_markup=cancel_markup,
        parse_mode="HTML"
    )
    return ENTER_SEM_NAME


async def add_sem_name_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input for new semester code."""
    user = update.effective_user
    if not _is_chief(user):
        return ConversationHandler.END

    sem_code = update.message.text.strip()
    branch_name = context.user_data.get("addsem_branch")
    if not branch_name:
        await update.message.reply_text("Session expired. Please restart with /addsem")
        return ConversationHandler.END

    try:
        with get_db() as db:
            b = add_semester_to_branch(db, branch_name, sem_code)
            if not b:
                await update.message.reply_text(f"⚠️ Branch '{branch_name}' not found.")
                return ConversationHandler.END
        context.user_data.pop("addsem_branch", None)
        await update.message.reply_text(
            f"✅ Semester <b>{html.escape(sem_code)}</b> added to <b>{html.escape(branch_name)}</b>!\n\n"
            f"Active semesters: {html.escape(b.semesters or '')}\n"
            f"Type /start or /admin to continue.",
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error(f"Error adding semester: {e}")
        await update.message.reply_text(f"⚠️ Database error adding semester: {e}")
    return ConversationHandler.END


async def cancel_add_sem_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle cancelling add semester flow."""
    context.user_data.pop("addsem_branch", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text("Add semester cancelled.\n\nType /start or /admin to return.")
    elif update.message:
        await update.message.reply_text("Add semester cancelled.\n\nType /start or /admin to return.")
    return ConversationHandler.END


# --- Add Subject Handlers ---
async def add_subj_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Add a subject dynamically to a branch & semester without touching code."""
    user = update.effective_user
    if not _is_chief(user):
        await _reject_unauthorized(update, "⛔ Unauthorized: Chief only.")
        return ConversationHandler.END

    args = context.args or []
    if len(args) >= 3:
        # One line: /addsubject CSE 3-1 MachineLearning
        branch_name = args[0].strip().upper()
        sem_code = args[1].strip()
        subject_name = " ".join(args[2:]).strip()
        full_sem = f"{branch_name} {sem_code}"
        try:
            with get_db() as db:
                b = add_semester_to_branch(db, branch_name, sem_code)
                if not b:
                    await update.message.reply_text(
                        f"⚠️ Branch '{branch_name}' not found. Add it first with /addbranch {branch_name}"
                    )
                    return ConversationHandler.END
                s = create_subject(db, name=subject_name, semester=full_sem)
            await update.message.reply_text(
                f"✅ Subject <b>{html.escape(s.name)}</b> added successfully to <b>{html.escape(full_sem)}</b>!\n\n"
                f"Students can now immediately upload and access notes for this subject.",
                parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Error adding subject: {e}")
            await update.message.reply_text(f"⚠️ Error: {e}")
        return ConversationHandler.END

    # Interactive flow
    try:
        with get_db() as db:
            branches = get_all_branches(db)
    except Exception:
        branches = []

    if not branches:
        await _reply_or_edit(update, "⚠️ No branches configured yet. Add one with /addbranch")
        return ConversationHandler.END

    keyboard = []
    row = []
    for b in branches:
        row.append(InlineKeyboardButton(f"🏛️ {b.name}", callback_data=f"addsub_br_{b.name}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_subj")])

    text = "📖 <b>Add Subject (Chief Only)</b>\n\nStep 1: Select Branch:"
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")
    return SELECT_BRANCH_FOR_SUBJ


async def add_subj_branch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle branch selection in add subject flow - show semesters."""
    query = update.callback_query
    if not _is_chief(update.effective_user):
        await query.answer("⛔ Unauthorized: Chief only.", show_alert=True)
        return ConversationHandler.END
    await query.answer()

    branch_name = query.data.replace("addsub_br_", "").strip()
    context.user_data["addsub_branch"] = branch_name

    semesters = ["2-2", "3-1"]
    try:
        with get_db() as db:
            b_obj = get_branch_by_name(db, branch_name)
            if b_obj and b_obj.semesters:
                semesters = [s.strip() for s in b_obj.semesters.split(",") if s.strip()]
    except Exception as e:
        logger.warning(f"Error reading branch semesters: {e}")

    keyboard = []
    row = []
    for sem in semesters:
        row.append(InlineKeyboardButton(f"🎓 {sem}", callback_data=f"addsub_sem_{sem}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_subj")])

    await query.edit_message_text(
        f"📖 <b>Add Subject — {html.escape(branch_name)}</b>\n\nStep 2: Select Semester:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML"
    )
    return SELECT_SEM_FOR_SUBJ


async def add_subj_sem_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle semester selection in add subject flow - prompt for subject name."""
    query = update.callback_query
    if not _is_chief(update.effective_user):
        await query.answer("⛔ Unauthorized: Chief only.", show_alert=True)
        return ConversationHandler.END
    await query.answer()

    sem_code = query.data.replace("addsub_sem_", "").strip()
    branch_name = context.user_data.get("addsub_branch", "CSE")
    full_sem = f"{branch_name} {sem_code}"
    context.user_data["addsub_semester"] = full_sem

    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_subj")]
    ])
    await query.edit_message_text(
        f"📖 <b>Add Subject to {html.escape(full_sem)}</b>\n\n"
        f"Step 3: Please reply with the Subject Name (e.g. <code>Machine Learning</code>, <code>AI</code>, <code>Signals &amp; Systems</code>):",
        reply_markup=cancel_markup,
        parse_mode="HTML"
    )
    return ENTER_SUBJ_NAME


async def add_subj_name_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input for subject name and save to DB."""
    user = update.effective_user
    if not _is_chief(user):
        return ConversationHandler.END

    subj_name = update.message.text.strip()
    if not subj_name:
        await update.message.reply_text("Subject name cannot be empty. Please enter a valid name:")
        return ENTER_SUBJ_NAME

    full_sem = context.user_data.get("addsub_semester")
    if not full_sem:
        await update.message.reply_text("Session expired. Please restart with /addsubject")
        return ConversationHandler.END

    try:
        with get_db() as db:
            s = create_subject(db, name=subj_name, semester=full_sem)
        context.user_data.pop("addsub_branch", None)
        context.user_data.pop("addsub_semester", None)
        await update.message.reply_text(
            f"✅ Subject <b>{html.escape(s.name)}</b> created successfully for <b>{html.escape(full_sem)}</b>!\n\n"
            f"It is now immediately available in the bot for notes upload and access.\n"
            f"Type /start or /admin to return.",
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error(f"Error creating subject: {e}")
        await update.message.reply_text(f"⚠️ Database error creating subject: {e}")
    return ConversationHandler.END


async def cancel_add_subj_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle cancelling add subject flow."""
    context.user_data.pop("addsub_branch", None)
    context.user_data.pop("addsub_semester", None)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text("Add subject cancelled.\n\nType /start or /admin to return.")
    elif update.message:
        await update.message.reply_text("Add subject cancelled.\n\nType /start or /admin to return.")
    return ConversationHandler.END


async def list_subjects_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List all registered subjects grouped by semester."""
    user = update.effective_user
    if not _is_chief(user):
        await _reject_unauthorized(update, "⛔ Unauthorized: Chief only.")
        return

    admin_back_markup = (
        InlineKeyboardMarkup([[InlineKeyboardButton("⏪ Admin Panel", callback_data="admin_panel")]])
        if update.callback_query
        else None
    )

    try:
        with get_db() as db:
            subjects = get_all_subjects(db)
        if not subjects:
            text = "No subjects registered yet in the database."
        else:
            from collections import defaultdict
            grouped = defaultdict(list)
            for s in subjects:
                grouped[s.semester].append(html.escape(s.name))

            lines = ["📚 <b>Registered Subjects in StudyFind:</b>", ""]
            for sem, subj_list in grouped.items():
                lines.append(f"🎓 <b>{html.escape(sem)}</b> ({len(subj_list)} subjects):")
                lines.append("  • " + ", ".join(subj_list))
                lines.append("")
            lines.append("To add a new subject, use: <code>/addsubject</code>")
            text = "\n".join(lines).strip()
            if len(text) > 4000:
                text = text[:3960] + "\n\n...(list truncated)"

        await _reply_or_edit(update, text, reply_markup=admin_back_markup, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Error listing subjects: {e}")
        await _reply_or_edit(update, f"⚠️ Error: {e}", reply_markup=admin_back_markup)



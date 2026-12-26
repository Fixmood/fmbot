"""Thread tool tags are allowlisted labels, never authority grants."""

TAG_TOOLS = {
    "web": {"web_search", "web_browse", "bili_search"},
    "media": {"ai_draw", "audio_generate", "typst_render", "meme_pick", "send_file"},
    "typing": {"typing_domain", "typing_query", "fanqie_reading"},
    "memory": {"chat_log", "chat_search", "inspect_chat_image", "memory_search", "sender_memory", "chat_memory", "memory_save"},
    "code": {"project_manage", "code_exec", "code_git", "run_shell", "run_python", "workspace_read", "workspace_write"},
    "qq": {"qq_group_members", "qq_member_info", "qq_like_max", "relay_message", "qzone_read", "qzone_interact", "qzone_publish"},
    "tasks": {"schedule", "goal_add", "goal_complete", "goal_list"},
}

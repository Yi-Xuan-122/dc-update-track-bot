from typing import Set
import re
import datetime
import logging
import discord
from typing import Optional, Dict, Any, List, Callable
from src.config import get_config
from src.core.timeutil import convert_to_local_timezone as _convert_time
from dataclasses import replace
from src.llm.types import ContentPart, ImagePart, Message, Role, TextPart
import random
log = logging.getLogger(__name__)



def convert_to_local_timezone(utc_dt: datetime.datetime) -> datetime.datetime:
    return _convert_time(utc_dt, get_config().summary.utc_zone)


def _is_image_attachment(attachment: Any) -> bool:
    content_type = (getattr(attachment, "content_type", None) or "").lower()
    if content_type:
        return content_type.startswith("image/")
    url = (
        getattr(attachment, "url", None)
        or getattr(attachment, "proxy_url", None)
        or ""
    )
    normalized = url.split("?", 1)[0].lower()
    return normalized.endswith(
        (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif")
    )


def _image_attachment_urls(attachments: Any) -> List[str]:
    urls: List[str] = []
    for attachment in attachments or []:
        if not _is_image_attachment(attachment):
            continue
        url = getattr(attachment, "url", None)
        if url:
            urls.append(url)
    return urls


def parse_user_ids(members: Optional[str]) -> Set[int]:
    """解析成员 Mention。

    None 表示未提供 members，返回空集合，调用方据此总结全部成员。
    提供了参数但没有有效 Mention 时抛出 ValueError，调用方必须明确
    拒绝，不能把无效筛选扩大为全部成员。
    """

    if members is None:
        return set()
    ids_str = re.findall(r"<@!?(\d+)>", members)
    user_ids = {int(uid) for uid in ids_str}
    if not user_ids:
        raise ValueError("members 参数中没有可识别的成员 Mention")
    return user_ids


async def summary_prompt_callback(
    text: str,
    img_urls: Optional[List[str]] = None,
    main_prompt: Optional[List[Message]] = None,
) -> List[Message]:
    messages: List[Message] = list(main_prompt or [])
    parts: List[ContentPart] = []
    if text:
        parts.append(TextPart(text))
    if img_urls and get_config().chat.image_view:
        for url in img_urls:
            parts.append(ImagePart(url=url))
    if not parts:
        return messages
    if messages and messages[-1].role is Role.USER:
        messages[-1] = replace(
            messages[-1], parts=messages[-1].parts + tuple(parts)
        )
    else:
        messages.append(Message(role=Role.USER, parts=tuple(parts)))
    return messages


post_processing = Callable[..., Any]

async def parse_message_history_to_prompt(
    message: List[discord.Message],
    post_processing_callback: post_processing,
    members_ids: Set[int] | None = None,
) -> List[Message]:
    #期望获得一个discord message对象，把它们一层一层转化为LLM总结的prompt
    #我应该是接受一个discord.Message对象，还有一个回调函数作为内部处理的函数以转化为openai对象，最后返回一个prompt的JSON对象
    #我们的目标是:
    #1.根据时间戳判断，消息间隔大于5min则插入一个 提示时间过去多少 的prompt
    #2.reply逻辑，解析到reference属性，则留下一个<reply:[自增id]>，然后在一个字典中记录，从以前的消息中遍历id，若没有则在API处获取
    #3.img逻辑，若IMG_VIEW!=False，解析到attachments属性，则传递img的url参数
    previous_time: datetime.datetime | None = None
    current_time: datetime.datetime | None = None
    main_prompt: List[Message] = []
    message_id_hash:Dict[int,str] = {} #建立一个message.id -> reply_str的hash表{"message_id":"{str}"}
    seen_members = {}
    name_usage_count = {}
    Seed: int = random.randint(100000,999999)
    start_str: str = ""
    first_start_time_str: str = ""
    for items in message:
        if members_ids and (items.author.id not in members_ids):
            continue
        
        minutes_passed = None
        pass_time_str = ""
        start_str = "" 

        if not current_time:
            #说明是第一条消息，尚未初始化
            current_time = items.created_at
            start_str = f"[本次全部的System Seed为: {Seed}，请注意核对]\n\n[System Seed:{Seed}]: ---聊天记录开始---\n\n"
            first_start_time_str = f" \n[时间:{convert_to_local_timezone(items.created_at)}]\n"
            pass
        else:
            previous_time = current_time
            current_time = items.created_at

        #开始字符串解析，准备
        author_id = items.author.id
        if author_id not in seen_members:
            raw_name = items.author.display_name
            if raw_name in name_usage_count:
                name_usage_count[raw_name] += 1
                # 如果重名，格式化为 "名字 (2)"
                unique_name = f"{raw_name} ({name_usage_count[raw_name]})"
            else:
                name_usage_count[raw_name] = 1
                unique_name = raw_name
            seen_members[author_id] = unique_name
        nickname = seen_members[author_id]
        human_text = items.content.replace("】", " ] ")
        img_urls :List[str] = _image_attachment_urls(items.attachments)
        # 检查是否有 forwarding snapshots
        if hasattr(items, 'snapshots') and getattr(items, 'snapshots', None):
            for snapshot in getattr(items, 'snapshots'):
                # snapshot 包含了被转发消息的快照
                fwd_content = snapshot.content
                if fwd_content:
                    human_text += f"\n ↳ [Forwarded]: \"{fwd_content.replace('】', ' ] ')}\""
                    
                    # 提取转发消息中的附件
                if get_config().chat.image_view and snapshot.attachments:
                    img_urls.extend(_image_attachment_urls(snapshot.attachments))

        current_text =f"【<display_name:\"{nickname}\"> say : \"{human_text}\" 】\n"

        if items.reference and items.reference.message_id: #说明回复了某一天消息
            reply_id = items.reference.message_id
            reply_str = message_id_hash.get(reply_id)
            if reply_str != None:
                pass
            else:
                reply_str = f"[<@reply_to:{items.reference.message_id}>]\n"#需要使用API获取
            current_text = reply_str + current_text

        if previous_time:
            time_diff = current_time - previous_time
            if time_diff.total_seconds() > 300:
                minutes_passed = int(time_diff.total_seconds() // 60)
            else:
                minutes_passed = None
            
            if minutes_passed:
                pass_time_str = f"\n[System Seed:{Seed}]: ---(过了{minutes_passed}分钟后，当前时间:{convert_to_local_timezone(items.created_at)})\n"
        
        #最后组合字符串：
        final_str = current_text
        if start_str:
            final_str = start_str + first_start_time_str + final_str
        if minutes_passed:
            final_str = pass_time_str + final_str
        main_prompt = await post_processing_callback(final_str,img_urls,main_prompt)
        #将此次的存入hash表中：
        if len(current_text) > 30:
            short_text = current_text[:30]+"......"
        else:
            short_text = current_text
        message_id_hash[items.id] = f"[reply to -> '{short_text}' from {nickname}(At {convert_to_local_timezone(items.created_at)})] "

    #结束for循环，说明聊天记录已全部封装入一个user input
    member_list_parts = [f"\n\n[System Seed:{Seed}]: ---聊天记录结束---", "<members_list>"]
    for m_id, m_name in seen_members.items():
        member_list_parts.append(f"<display_name=\"{m_name}\">:\"{m_id}\"")
    member_list_parts.append("</members_list>")
    end_str = "\n".join(member_list_parts)
    main_prompt = await post_processing_callback(end_str, None, main_prompt)
    
    return main_prompt
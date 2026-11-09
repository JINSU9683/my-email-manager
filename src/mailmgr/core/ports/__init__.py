"""기능 사이에 전달하는 공통 포트."""

from mailmgr.core.ports.mail import MailAttachment, MailBody, MailFile, MailImage, MailReadPort, MailView
from mailmgr.core.ports.search import SearchPort

__all__ = ["MailAttachment", "MailBody", "MailFile", "MailImage", "MailReadPort", "MailView", "SearchPort"]

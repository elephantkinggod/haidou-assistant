"""极简暗金海克斯悬浮卡片样式表。"""

from __future__ import annotations

MINI_CARD_STYLESHEET = """
QWidget#MiniCardRoot {
    background-color: rgba(14, 20, 32, 236);
    border: 1px solid rgba(200, 170, 110, 185);
    border-radius: 9px;
    color: #E8EEF7;
    font-family: "Microsoft YaHei UI", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 12px;
}
QLabel {
    color: #E8EEF7;
    font-size: 12px;
}
QLabel#HeroTitleLabel {
    color: #F0E6D2;
    font-size: 13px;
    font-weight: bold;
}
QLabel#SkillOrderLabel {
    color: #5CE1E6;
    font-size: 13px;
    font-weight: bold;
}
QLabel#MutedLabel {
    color: #9FB0C7;
    font-size: 11px;
}
QPushButton#StylePill {
    background-color: rgba(34, 48, 68, 210);
    color: #C7D4E6;
    border: 1px solid rgba(130, 155, 185, 110);
    border-radius: 5px;
    padding: 2px 7px;
    font-size: 11px;
}
QPushButton#StylePill:hover {
    border-color: #C8AA6E;
    color: #FFFFFF;
}
QPushButton#StylePill:checked {
    background-color: rgba(200, 170, 110, 75);
    border-color: #F0E6D2;
    color: #FFE49E;
    font-weight: bold;
}
"""

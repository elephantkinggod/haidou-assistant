"""极简暗金海克斯悬浮卡片样式表。"""

from __future__ import annotations

MINI_CARD_STYLESHEET = """
QFrame#MiniCardRoot {
    background-color: rgba(13, 19, 31, 240);
    border: 1px solid rgba(200, 170, 110, 185);
    border-radius: 10px;
    color: #E8EEF7;
    font-family: "Microsoft YaHei UI", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 12px;
}
QFrame#BuildBox {
    background-color: rgba(22, 31, 48, 195);
    border: 1px solid rgba(130, 155, 185, 65);
    border-radius: 7px;
}
QFrame#DividerLine {
    background-color: rgba(200, 170, 110, 45);
    max-height: 1px;
}
QLabel {
    color: #E8EEF7;
    font-size: 12px;
}
QLabel#HeroTitleLabel {
    color: #F0E6D2;
    font-size: 14px;
    font-weight: bold;
}
QLabel#SkillOrderLabel {
    color: #5CE1E6;
    font-size: 13px;
    font-weight: bold;
}
QLabel#SectionTitleLabel {
    color: #C8AA6E;
    font-size: 11px;
    font-weight: bold;
}
QLabel#MutedLabel {
    color: #9FB0C7;
    font-size: 11px;
}
QLabel#ItemChip {
    background-color: rgba(31, 44, 66, 210);
    color: #E8EEF7;
    border: 1px solid rgba(120, 148, 182, 85);
    border-radius: 5px;
    padding: 4px 8px;
    font-size: 12px;
}
QLabel#ItemChipAccent {
    background-color: rgba(58, 48, 28, 215);
    color: #FFE49E;
    border: 1px solid rgba(200, 170, 110, 165);
    border-radius: 5px;
    padding: 4px 8px;
    font-size: 12px;
    font-weight: bold;
}
QPushButton#StylePill {
    background-color: rgba(32, 46, 68, 215);
    color: #C7D4E6;
    border: 1px solid rgba(130, 155, 185, 110);
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
}
QPushButton#StylePill:hover {
    border-color: #C8AA6E;
    color: #FFFFFF;
}
QPushButton#StylePill:checked {
    background-color: rgba(200, 170, 110, 80);
    border-color: #F0E6D2;
    color: #FFE49E;
    font-weight: bold;
}
"""

"""User-only login prompts on the interactive desktop, never in MCP."""
import subprocess
import sys


class Cancelled(Exception):
    pass


class Dialogs:
    title = "StrideAtlas MCP · 本机登录"

    def __enter__(self):
        self.root = None
        if sys.platform != "darwin":
            import tkinter as tk
            self.root = tk.Tk()
            self.root.withdraw()
        return self

    def __exit__(self, kind, error, trace):
        try:
            if kind and kind is not Cancelled:
                self.message("登录未完成。请检查网络、地区和账号，稍后再试。请勿在聊天中发送密码或验证码。")
        finally:
            if self.root:
                self.root.destroy()

    def apple(self, script, *args):
        # User-entered values never appear in shell arguments, files or logs.
        result = subprocess.run(
            ["/usr/bin/osascript", "-", self.title, *args],
            input="on run argv\n" + script + "\nend run", text=True, encoding="utf-8",
            capture_output=True, check=False)
        if result.returncode:
            raise Cancelled()
        return result.stdout.removesuffix("\n")

    def message(self, text):
        if self.root:
            from tkinter import messagebox
            messagebox.showinfo(self.title, text, parent=self.root)
        else:
            self.apple('display dialog (item 2 of argv) with title (item 1 of argv) buttons {"好"} default button 1', text)

    def ask(self, text, hidden=False):
        if self.root:
            from tkinter import simpledialog
            value = simpledialog.askstring(self.title, text, parent=self.root, show="*" if hidden else "")
            if value is None:
                raise Cancelled()
            return value
        return self.apple(
            'set response to display dialog (item 2 of argv) with title (item 1 of argv) '
            'default answer "" buttons {"取消", "继续"} default button 2 cancel button 1'
            + (" with hidden answer" if hidden else "") + "\nreturn text returned of response", text)

    def password(self, text):
        return self.ask(text, True)

    def region(self):
        text = ("使用已有佳明账号。登录凭据通过非官方客户端提交给 Garmin，令牌保存在本机。"
                "\n请不要让 AI 截屏或代填密码。\n\n请选择账号地区 / Region")
        if self.root:
            from tkinter import messagebox
            value = messagebox.askyesnocancel(self.title, text + "\n是：中国大陆\n否：国际区", parent=self.root)
            if value is None:
                raise Cancelled()
            return "cn" if value else "global"
        result = self.apple('return button returned of (display dialog (item 2 of argv) with title '
                            '(item 1 of argv) buttons {"取消","国际区","中国大陆"} cancel button 1)', text)
        return "cn" if result == "中国大陆" else "global"

    def watch(self, devices):
        items = list(devices.items())
        if not items:
            return None, None
        labels = [f"{i}. {name} (…{str(key)[-4:]})" for i, (key, name) in enumerate(items, 1)]
        while True:
            value = self.ask("选择默认手表，输入编号。只读可跳过。\n0. 暂不选择\n" + "\n".join(labels)).strip()
            if value in ("", "0"):
                return None, None
            if value.isdecimal() and 1 <= int(value) <= len(items):
                return items[int(value) - 1]
            self.message("请输入列表中的编号，或输入 0 跳过。")

    def done(self):
        self.message("已登录。可以回到 AI 客户端继续验证只读连接。\nSigned in. Continue in your AI client.")

"""Windows MP4 merger. Python 3.10+, Tkinter, FFmpeg and FFprobe."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


class MergeError(Exception):
    pass


class Cancelled(MergeError):
    pass


def scan_mp4(directory: Path) -> list[Path]:
    return sorted((p.resolve() for p in directory.iterdir()
                   if p.is_file() and p.suffix.lower() == '.mp4'),
                  key=lambda p: p.name.casefold())


def find_tools(value: str) -> tuple[str, str]:
    value = value.strip().strip('"')
    ffmpeg = shutil.which(value) if value else None
    if not ffmpeg and value and Path(value).is_file():
        ffmpeg = str(Path(value).resolve())
    if not ffmpeg:
        raise MergeError('FFmpeg를 찾지 못했습니다. FFmpeg 실행 파일을 지정하세요.')
    sibling = Path(ffmpeg).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    ffprobe = str(sibling) if sibling.is_file() else shutil.which('ffprobe')
    if not ffprobe:
        raise MergeError('FFprobe를 찾지 못했습니다. ffprobe.exe를 ffmpeg.exe 옆에 두세요.')
    return ffmpeg, ffprobe


def run_tool(args: list[str], cancel: threading.Event, timeout: float) -> str:
    """No shell; bounded logs on disk, cancellation, and a hidden Windows console."""
    if cancel.is_set():
        raise Cancelled('병합을 취소했습니다.')
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout,
                                stderr=stderr,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        started = time.monotonic()
        try:
            while proc.poll() is None:
                if cancel.wait(0.15):
                    raise Cancelled('병합을 취소했습니다.')
                if time.monotonic() - started > timeout:
                    raise MergeError('작업 제한 시간을 초과했습니다.')
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if cancel.is_set():
            raise Cancelled('병합을 취소했습니다.')
        if proc.returncode:
            stderr.seek(0, os.SEEK_END)
            stderr.seek(max(0, stderr.tell() - 16000))
            raise MergeError(stderr.read().decode('utf-8', errors='replace').strip()
                             or f'FFmpeg 도구 오류 (종료 코드 {proc.returncode})')
        stdout.seek(0)
        return stdout.read().decode('utf-8', errors='replace')


def probe(path: Path, ffprobe: str, cancel: threading.Event) -> dict:
    try:
        result = json.loads(run_tool([ffprobe, '-v', 'error', '-show_streams',
                                     '-show_format', '-of', 'json', str(path)], cancel, 60))
    except json.JSONDecodeError as exc:
        raise MergeError(f'미디어 정보를 읽지 못했습니다: {path.name}') from exc
    if not any(s.get('codec_type') == 'video' for s in result.get('streams', [])):
        raise MergeError(f'영상 스트림이 없습니다: {path.name}')
    return result


def stream_signature(info: dict) -> list[dict]:
    fields = ('codec_type', 'codec_name', 'profile', 'codec_tag_string', 'time_base',
              'width', 'height', 'pix_fmt', 'r_frame_rate', 'sample_aspect_ratio',
              'sample_rate', 'channels', 'channel_layout')
    return [{k: stream.get(k) for k in fields} for stream in info['streams']]


def validate_paths(inputs: list[Path], output: Path) -> None:
    if len(inputs) < 2:
        raise MergeError('병합할 MP4 파일을 2개 이상 추가하세요.')
    if output.suffix.lower() != '.mp4':
        raise MergeError('출력 파일 확장자는 .mp4여야 합니다.')
    if output.resolve() in [p.resolve() for p in inputs]:
        raise MergeError('원본 파일을 출력 파일로 지정할 수 없습니다.')
    if output.exists():
        raise MergeError('출력 파일이 이미 존재합니다. 다른 이름을 지정하세요.')
    if not output.parent.is_dir():
        raise MergeError('출력 폴더가 존재하지 않습니다.')
    for path in inputs:
        if not path.is_file():
            raise MergeError(f'원본 파일을 찾을 수 없습니다: {path}')


def concat_line(path: Path) -> str:
    value = path.resolve().as_posix()
    if '\n' in value or '\r' in value:
        raise MergeError('파일 경로에 줄바꿈 문자를 사용할 수 없습니다.')
    return "file '" + value.replace("'", "'\\''") + "'\n"


def merge_files(inputs: list[Path], output: Path, executable: str,
                cancel: threading.Event, report=lambda text: None) -> None:
    output = output.resolve()
    validate_paths(inputs, output)
    ffmpeg, ffprobe = find_tools(executable)
    reference = None
    for index, path in enumerate(inputs, 1):
        report(f'영상 호환성 확인 {index}/{len(inputs)}: {path.name}')
        signature = stream_signature(probe(path, ffprobe, cancel))
        if reference is None:
            reference = signature
        elif signature != reference:
            raise MergeError(f'영상/음성 형식이 서로 다릅니다: {path.name}\n'
                             '코덱, 해상도, 프레임 속도, 음성 구성 등이 같은 파일을 선택하세요.\n'
                             '이 프로그램은 화질을 유지하는 무재인코딩 병합을 사용합니다.')
    # A sibling temporary directory keeps final publication on the same volume.
    with tempfile.TemporaryDirectory(prefix='mp4_merge_', dir=output.parent) as tmp:
        temporary = Path(tmp)
        manifest = temporary / 'inputs.ffconcat'
        manifest.write_text('ffconcat version 1.0\n' + ''.join(map(concat_line, inputs)),
                            encoding='utf-8')
        staged = temporary / 'merged.mp4'
        report('FFmpeg로 병합 중… (파일 크기에 따라 시간이 걸릴 수 있습니다)')
        run_tool([ffmpeg, '-hide_banner', '-nostdin', '-v', 'warning', '-n',
                  '-f', 'concat', '-safe', '0', '-i', str(manifest), '-map', '0',
                  '-c', 'copy', '-movflags', '+faststart', str(staged)], cancel, 86400)
        if not staged.is_file() or staged.stat().st_size == 0:
            raise MergeError('FFmpeg가 유효한 출력 파일을 생성하지 못했습니다.')
        report('결과 파일 확인 중…')
        probe(staged, ffprobe, cancel)
        if cancel.is_set():
            raise Cancelled('병합을 취소했습니다.')
        # Windows rename never overwrites an existing destination (including races).
        if os.name == 'nt':
            os.rename(staged, output)
        else:
            os.link(staged, output)  # Also refuse overwrites when tested on POSIX.


class App(tk.Tk):
    def __init__(self, directory: Path):
        super().__init__()
        self.title('MP4 병합 프로그램')
        self.geometry('1000x680')
        self.minsize(800, 560)
        self.directory = directory.resolve()
        self.available: list[Path] = []
        self.items: list[Path] = []
        self.events: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.close_pending = False
        self.controls = []
        self.folder = tk.StringVar(value=str(self.directory))
        self.output = tk.StringVar(value='merged.mp4')
        bundled = Path(__file__).resolve().parent / 'ffmpeg.exe'
        self.ffmpeg = tk.StringVar(value=str(bundled) if bundled.is_file() else 'ffmpeg')
        self.status = tk.StringVar(value='MP4 파일을 선택하고 병합 목록에 추가하세요.')
        self.build()
        self.refresh()
        self.protocol('WM_DELETE_WINDOW', self.on_close)
        self.after(100, self.poll)

    def button(self, parent, text, command, **pack):
        widget = ttk.Button(parent, text=text, command=command)
        widget.pack(**pack)
        self.controls.append(widget)
        return widget

    def build(self):
        outer = ttk.Frame(self, padding=14)
        outer.pack(fill='both', expand=True)
        row = ttk.Frame(outer)
        row.pack(fill='x', pady=(0, 10))
        ttk.Label(row, textvariable=self.folder, anchor='w').pack(side='left', fill='x', expand=True)
        self.button(row, '폴더 선택', self.choose_folder, side='left', padx=4)
        self.button(row, '새로 고침', self.refresh, side='left')
        lists = ttk.Frame(outer)
        lists.pack(fill='both', expand=True)
        self.source_list = self.make_list(lists, '현재 폴더의 MP4 (Ctrl / Shift로 복수 선택)')
        middle = ttk.Frame(lists, padding=8)
        middle.pack(side='left', fill='y')
        self.button(middle, '추가 →', self.add, pady=(60, 10))
        self.button(middle, '모두 추가', self.add_all, pady=4)
        self.merge_list = self.make_list(lists, '병합 순서 (위에서 아래로)')
        side = ttk.Frame(lists, padding=(8, 0, 0, 0))
        side.pack(side='left', fill='y')
        for text, action in [('위로 ↑', lambda: self.move(-1)),
                             ('아래로 ↓', lambda: self.move(1)),
                             ('선택 제거', self.remove), ('목록 비우기', self.clear)]:
            self.button(side, text, action, pady=5)
        self.source_list.bind('<Double-Button-1>', lambda event: self.add())
        for label, variable, action in [('출력 파일', self.output, self.choose_output),
                                        ('FFmpeg', self.ffmpeg, self.choose_ffmpeg)]:
            row = ttk.Frame(outer)
            row.pack(fill='x', pady=(12, 0))
            ttk.Label(row, text=label, width=10).pack(side='left')
            entry = ttk.Entry(row, textvariable=variable)
            entry.pack(side='left', fill='x', expand=True)
            self.controls.append(entry)
            self.button(row, '찾아보기', action, side='left', padx=(8, 0))
        ttk.Label(outer, text='원본과 기존 출력은 덮어쓰지 않습니다. 같은 영상·음성 형식의 MP4를 화질 손실 없이 병합합니다.',
                  wraplength=900).pack(anchor='w', pady=12)
        bottom = ttk.Frame(outer)
        bottom.pack(fill='x')
        self.button(bottom, '병합 시작', self.start, side='left')
        self.stop_button = ttk.Button(bottom, text='취소', command=self.stop, state='disabled')
        self.stop_button.pack(side='left', padx=8)
        self.progress = ttk.Progressbar(bottom, mode='indeterminate')
        self.progress.pack(side='left', fill='x', expand=True)
        ttk.Label(outer, textvariable=self.status, wraplength=920).pack(anchor='w', pady=(10, 0))
        self.log = tk.Text(outer, height=5, wrap='word', state='disabled')
        self.log.pack(fill='x', pady=(8, 0))

    def make_list(self, parent, title):
        frame = ttk.LabelFrame(parent, text=title, padding=6)
        frame.pack(side='left', fill='both', expand=True)
        scrollbar = ttk.Scrollbar(frame)
        scrollbar.pack(side='right', fill='y')
        box = tk.Listbox(frame, selectmode=tk.EXTENDED, exportselection=False,
                         yscrollcommand=scrollbar.set, width=30)
        box.pack(fill='both', expand=True)
        scrollbar.config(command=box.yview)
        self.controls.append(box)
        return box

    def refresh(self):
        try:
            files = scan_mp4(self.directory)
        except OSError as exc:
            messagebox.showerror('폴더 조회 오류', str(exc), parent=self)
            return
        self.available = files
        self.source_list.delete(0, tk.END)
        for path in files:
            self.source_list.insert(tk.END, path.name)
        self.status.set(f'MP4 {len(files)}개 · 병합 목록 {len(self.items)}개')

    def choose_folder(self):
        value = filedialog.askdirectory(initialdir=self.directory, parent=self)
        if value:
            self.directory = Path(value).resolve()
            self.folder.set(str(self.directory))
            self.clear()
            self.refresh()

    def choose_output(self):
        value = filedialog.asksaveasfilename(parent=self, initialdir=self.directory,
                    initialfile='merged.mp4', defaultextension='.mp4',
                    filetypes=[('MP4 동영상', '*.mp4')])
        if value:
            self.output.set(value)

    def choose_ffmpeg(self):
        value = filedialog.askopenfilename(parent=self, title='ffmpeg.exe 선택',
                                           filetypes=[('FFmpeg', 'ffmpeg.exe'), ('모든 파일', '*')])
        if value:
            self.ffmpeg.set(value)

    def redraw(self, selection=()):
        self.merge_list.delete(0, tk.END)
        for index, path in enumerate(self.items, 1):
            self.merge_list.insert(tk.END, f'{index:02d}. {path.name}')
        for index in selection:
            self.merge_list.selection_set(index)

    def add(self):
        if self.busy:
            return
        self.add_indices(self.source_list.curselection())

    def add_all(self):
        self.add_indices(range(len(self.available)))

    def add_indices(self, indices):
        for index in indices:
            if self.available[index] not in self.items:
                self.items.append(self.available[index])
        self.redraw()

    def remove(self):
        for index in reversed(self.merge_list.curselection()):
            del self.items[index]
        self.redraw()

    def clear(self):
        self.items.clear()
        self.redraw()

    def move(self, direction):
        selected = set(self.merge_list.curselection())
        for index in sorted(selected, reverse=direction > 0):
            target = index + direction
            if 0 <= target < len(self.items) and target not in selected:
                self.items[index], self.items[target] = self.items[target], self.items[index]
                selected.remove(index)
                selected.add(target)
        self.redraw(sorted(selected))

    def start(self):
        if self.busy:
            return
        try:
            if not self.output.get().strip():
                raise MergeError('출력 파일명을 입력하세요.')
            output = Path(self.output.get().strip()).expanduser()
            if not output.is_absolute():
                output = self.directory / output
            output = output.resolve()
            inputs = self.items.copy()
            validate_paths(inputs, output)
            find_tools(self.ffmpeg.get())
        except (OSError, ValueError, MergeError) as exc:
            messagebox.showerror('병합 준비 오류', str(exc), parent=self)
            return
        self.busy = True
        self.cancel.clear()
        for widget in self.controls:
            widget.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.progress.start(12)
        executable = self.ffmpeg.get()
        def worker():
            try:
                merge_files(inputs, output, executable, self.cancel,
                            lambda text: self.events.put(('status', text)))
                self.events.put(('done', str(output)))
            except Cancelled as exc:
                self.events.put(('cancelled', str(exc)))
            except Exception as exc:
                self.events.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def stop(self):
        self.cancel.set()
        self.stop_button.configure(state='disabled')
        self.status.set('취소 및 임시 파일 정리 중…')

    def poll(self):
        while True:
            try:
                kind, text = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'status':
                self.status.set(text)
                continue
            self.busy = False
            self.progress.stop()
            for widget in self.controls:
                widget.configure(state='normal')
            self.stop_button.configure(state='disabled')
            self.status.set('병합 완료: ' + text if kind == 'done' else
                            '취소했습니다.' if kind == 'cancelled' else '병합에 실패했습니다. 아래 오류 내용을 확인하세요.')
            self.log.configure(state='normal')
            self.log.delete('1.0', tk.END)
            self.log.insert(tk.END, text)
            self.log.configure(state='disabled')
            if self.close_pending:
                self.destroy()
                return
            if kind == 'done':
                self.refresh()
                self.status.set('병합 완료: ' + text)
                messagebox.showinfo('병합 완료', f'저장한 파일:\n{text}', parent=self)
            elif kind == 'error':
                messagebox.showerror('병합 실패', text, parent=self)
        self.after(100, self.poll)

    def on_close(self):
        if self.busy:
            if messagebox.askyesno('종료', '병합을 취소하고 종료할까요?', parent=self):
                self.close_pending = True
                self.stop()
        else:
            self.destroy()


def main():
    parser = argparse.ArgumentParser(description='현재 작업 폴더의 MP4를 선택하여 병합합니다.')
    parser.add_argument('--directory', type=Path, default=Path.cwd(), help='조회할 폴더 (기본: 현재 작업 폴더)')
    args = parser.parse_args()
    app = App(args.directory)
    app.mainloop()


if __name__ == '__main__':
    main()

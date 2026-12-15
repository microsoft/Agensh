#!/usr/bin/env python3
"""Package a built main as a native command and source-free runtime artifacts.

Runs inside the same task image as the build and tester. Python modules become
unchecked-hash bytecode; tiny system loaders preserve module discovery and direct
script invocation without distributing worker source. No program code is run.
"""
import importlib.util
from pathlib import Path
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile


TEST_DIRS = frozenset(('tests', 'test', 'probes', '.git', '__pycache__', '.pytest_cache'))
SOURCE_SUFFIXES = frozenset(('.c', '.cc', '.cpp', '.cxx', '.h', '.hh', '.hpp',
    '.rs', '.go', '.java', '.ts', '.tsx', '.js', '.jsx', '.pyi', '.sh', '.pyc', '.pyo'))
LOADER = ('# System loader for a compiled program module.\n'
          'from importlib.util import cache_from_source as _pbench_cache\n'
          'with open(_pbench_cache(__file__), "rb") as _pbench_bytecode:\n'
          ' exec(__import__("marshal").loads(_pbench_bytecode.read()[16:]))\n')
SHELLS = frozenset(('sh', 'bash', 'dash', 'ksh', 'zsh'))
# Starts lead[0] with the arguments lead[], then the command's own path (or, with `entry`, the file of
# that name beside the command), then the command's arguments. Working directory, environment, streams
# and signals are those of an ordinary local exec.
LAUNCHER = '''#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
int main(int argc, char **argv) {
 int count=sizeof(lead)/sizeof(*lead);
 char path[PATH_MAX]; ssize_t n=readlink("/proc/self/exe",path,sizeof(path)-1);
 if(n<0){perror("executable");return 127;} path[n]=0;
 char **args=calloc((size_t)argc+count+2,sizeof(char*)); if(!args)return 127;
 for(int i=0;i<count;i++)args[i]=lead[i];
 args[count]=path;
 if(entry){char *end=strrchr(path,'/');if(!end)return 127;*end=0;
  size_t length=strlen(path)+strlen(entry)+2;char *file=malloc(length);if(!file)return 127;
  snprintf(file,length,"%s/%s",path,entry);args[count]=file;
 }
 for(int i=1;i<argc;i++)args[count+i]=argv[i];
 execv(lead[0],args);perror("executable");return 127;
}
'''


def excluded(relative):
    return (any(part.casefold() in TEST_DIRS or part.casefold().startswith(('test_', 'probe_'))
                for part in relative.parts)
            or relative.name.casefold().startswith(('test_', 'probe_', 'readme'))
            or relative.name.casefold().endswith(('_test.py', '_tests.py'))
            or relative.name in ('compile.sh', 'Makefile', 'CMakeLists.txt')
            or relative.suffix.casefold() in SOURCE_SUFFIXES)


def runtime_files(source, destination):
    for path in sorted(source.rglob('*')):
        relative = path.relative_to(source)
        if excluded(relative) or relative.name == 'executable' or not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(source):
            continue
        target_relative = resolved.relative_to(source)
        if excluded(target_relative) or (path.suffix != '.py' and resolved.suffix == '.py'):
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == '.py':
            target.write_text(LOADER)
            py_compile.compile(str(path), cfile=importlib.util.cache_from_source(str(target)),
                dfile=str(target), doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            Path(importlib.util.cache_from_source(str(target))).chmod(0o644)
        else:
            shutil.copyfile(path, target)
            target.chmod(0o644 | (path.stat().st_mode & 0o111))


def shell_command(first):
    """The shell a script's first line asks for, with its options: what the kernel would start."""
    words = first[2:].split() if first.startswith('#!') else []
    if words and Path(words[0]).name == 'env':
        words = [word for word in words[1:] if word != '-S']
    if not words or Path(words[0]).name not in SHELLS:
        return None
    shell = words[0] if Path(words[0]).is_absolute() and Path(words[0]).exists() else shutil.which(Path(words[0]).name)
    if shell is None:
        raise ValueError(f'the built executable is a {Path(words[0]).name} script, and this image has no such shell')
    return [shell, *words[1:]]


def entrypoint(source):
    executable = source / 'executable'
    data = executable.read_bytes()
    if data.startswith(b'\x7fELF'):
        return 'native', None
    text = data.decode('utf-8')
    first = text.split('\n', 1)[0]
    if 'python' in first:
        return 'python', executable
    # Common compile.sh output delegates to a Python script beside itself.
    if re.search(r'\bexec\s+(?:\S*/)?python[\d.]*\b', text):
        # The script's path as the wrapper writes it, after the variable that holds its own directory.
        match = re.search(r'(?:\$\{?\w+\}?/)?([A-Za-z0-9_./-]+\.py)\b', text)
        if match:
            path = (source / match[1].lstrip('/')).resolve()
            if path.is_file() and path.is_relative_to(source):
                return 'python', path
        raise ValueError('cannot identify the built Python entry point')
    command = shell_command(first)
    if command:
        if Path(command[0]).name == 'bash':
            # Started with -c, bash has no source file to name; the launcher gives the command's path as $0.
            text = re.sub(r'\$\{BASH_SOURCE(?:\[0\])?(?=[^A-Za-z0-9_\[])', '${0', text)
            text = re.sub(r'\$BASH_SOURCE(?![A-Za-z0-9_\[])', '$0', text)
        return 'shell', [*command, '-c', text]
    raise ValueError('unsupported built executable format')


def c_string(text):
    return '"' + ''.join(chr(byte) if 32 <= byte < 127 and chr(byte) not in '"\\?' else f'\\{byte:03o}'
                         for byte in text.encode()) + '"'


def native_launcher(destination, lead, entry=None):
    code = (f'static char *lead[]={{{",".join(map(c_string, lead))}}};\n'
            f'static const char *entry={c_string(entry) if entry else "0"};\n' + LAUNCHER)
    with tempfile.TemporaryDirectory(prefix='pbench-command-') as temporary:
        path = Path(temporary) / 'launcher.c'
        path.write_text(code)
        subprocess.run(['cc', '-O2', str(path), '-o', str(destination)], check=True,
                       capture_output=True)


def package(source, destination):
    source = source.resolve()
    if destination.exists():
        raise ValueError('artifact destination must be new')
    if destination.resolve().is_relative_to(source):
        raise ValueError('artifact must be outside the worker repository')
    kind, entry = entrypoint(source)
    destination.mkdir(parents=True)
    if kind == 'native':
        runtime_files(source, destination)
        shutil.copyfile(source / 'executable', destination / 'executable')
    elif kind == 'shell':
        runtime_files(source, destination)
        native_launcher(destination / 'executable', entry)
    else:
        runtime = destination / 'runtime'
        runtime_files(source, runtime)
        entry_name = entry.relative_to(source).as_posix()
        bytecode = runtime / '.entry.pyc'
        py_compile.compile(str(entry), cfile=str(bytecode), dfile=str(runtime / entry_name),
                           doraise=True, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        bytecode.chmod(0o644)
        # As when Python runs the entry itself: its own directory comes first on the module path.
        bootstrap = ('import marshal,sys\nfrom pathlib import Path\n'
                     'root=Path(__file__).resolve().parent\n'
                     f'sys.path[0]=str((root/{entry_name!r}).parent)\n'
                     'sys.argv[0]=str(root.parent/"executable")\n'
                     f'__file__=str(root/{entry_name!r})\n'
                     '__package__=None\n'
                     'exec(marshal.loads((root/".entry.pyc").read_bytes()[16:]),globals())\n')
        with tempfile.TemporaryDirectory(prefix='pbench-bootstrap-') as temporary:
            path = Path(temporary) / 'bootstrap.py'
            path.write_text(bootstrap)
            py_compile.compile(str(path), cfile=str(runtime / '.bootstrap.pyc'), doraise=True)
            (runtime / '.bootstrap.pyc').chmod(0o644)
        native_launcher(destination / 'executable', [sys.executable], 'runtime/.bootstrap.pyc')
    (destination / 'executable').chmod(0o755)


if __name__ == '__main__':
    package(Path(sys.argv[1]), Path(sys.argv[2]))

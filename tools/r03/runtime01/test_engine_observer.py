#!/usr/bin/env python3
"""Test the actual native observer transport with mocked VM state and completion.
Not an engine-originated Unity execution; that requires the separate Players.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from test_reporting import STUB, ROOT


def main():
    cc = shutil.which('clang++') or shutil.which('g++')
    assert cc
    stub = STUB.replace('#include <cstdint>', '#include <cstdint>\n#include <string>')
    stub = stub.replace('enum class AssemblyShadowState', 'enum class AssemblyShadowError { Success=0 };\nenum class AssemblyShadowState')
    stub = stub.replace('static void GetState(AssemblyShadowState& s) { s=denied?AssemblyShadowState::FailedAfterCommit:(started?AssemblyShadowState::Committed:AssemblyShadowState::Disabled); }',
        'static AssemblyShadowError GetState(AssemblyShadowState& s) { s=denied?AssemblyShadowState::FailedAfterCommit:(started?AssemblyShadowState::Committed:AssemblyShadowState::Disabled); return AssemblyShadowError::Success; }\n'
        'static AssemblyShadowError GetRecoveryInfoJson(std::string& json) { json=R"({"published":true,"stateCode":9,"terminalFailureCode":13,"disposition":"RestartRequired"})"; return AssemblyShadowError::Success; }')
    assert 'static AssemblyShadowError GetState' in stub, 'Shared state stub must match exactly'
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / 'stub.h').write_text(stub)
        for name in ('il2cpp-config.h','il2cpp-class-internals.h','il2cpp-object-internals.h',
                     'il2cpp-tabledefs.h','vm/AssemblyShadow.h','vm/Image.h',
                     'vm/MetadataCache.h','vm/Object.h','vm/Class.h','vm/Exception.h','gc/GCHandle.h'):
            p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text('#include "stub.h"\n')
        header = ROOT / 'libil2cpp/vm/AssemblyShadowTerminalReporting.h'
        (root / 'vm/AssemblyShadowTerminalReporting.h').write_text('#include "' + str(header) + '"\n')
        source = ROOT / 'libil2cpp/vm/AssemblyShadowEngineReportingProbe.cpp'
        main_source = r'''
#include "stub.h"
#define IL2CPP_TYPE_VOID 0x01
#define IL2CPP_EXPORT
#define LIBIL2CPP_CODEGEN_API
using Il2CppMethodPointer = void (*)();
#include "PROBE_PATH"
#include <cassert>
static int mockQuitCalls=0;
static void MockQuit(int32_t) { ++mockQuitCalls; }
Il2CppMethodPointer il2cpp::vm::InternalCalls::Resolve(const char* name) {
 assert(std::strcmp(name, "UnityEngine.Application::Quit(System.Int32)")==0);
 return reinterpret_cast<Il2CppMethodPointer>(&MockQuit);
}
int main(int argc, char** argv) {
 assert(argc == 3);
 started=true; // Observer is armed only after the mock transaction commits.
 const char* run="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
 const char* sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
 R03_IR_EngineLoggerCalled();
 if(!std::strcmp(argv[2],"invalid")) {
  assert(R03_IR_ArmEngineWitness(argv[1],"short", "test",sha)==-1); return 0;
 }
 if(!std::strcmp(argv[2],"existing")) {
  assert(R03_IR_ArmEngineWitness(argv[1],run, "test",sha)==-3); return 0;
 }
 assert(R03_IR_ArmEngineWitness(argv[1],run,"test",sha)==1);
 denied=true;
 if(!std::strcmp(argv[2],"logger")) R03_IR_EngineLoggerCalled();
 Il2CppString sentinel{};
 const char* prefix="R03_ENGINE_UNHANDLED_";
 const std::string exact=std::string(prefix)+run;
 sentinel.length=static_cast<int32_t>(exact.size());
 for(size_t i=0;i<exact.size();++i) sentinel.chars[i]=static_cast<unsigned char>(exact[i]);
 Il2CppException error{};
 error.message=&sentinel;
 R03_IR_OnNativeEngineReportCompleted(&error);
 assert(mockQuitCalls==1);
 R03_IR_OnNativeEngineReportCompleted(&error);
 assert(mockQuitCalls==1); // same sentinel cannot request two owner quits
 il2cpp::vm::assembly_shadow_reporting::CompletedCounter().fetch_add(1,std::memory_order_release);
 if(!std::strcmp(argv[2],"positive")) return 0; // native atexit hook
 for(;;) std::this_thread::sleep_for(std::chrono::seconds(1));
}
'''.replace('PROBE_PATH', str(source))
        (root / 'main.cpp').write_text(main_source)
        exe = root / 'observer'
        cmd = [cc, '-std=c++17', '-Wall', '-Wextra', '-Werror', '-pedantic', '-pthread',
               '-DHYBRIDCLR_R03_RUNTIME_PROBE=1','-DHYBRIDCLR_ENABLE_ASSEMBLY_SHADOW=1',
               '-I' + str(root), '-I' + str(ROOT / 'libil2cpp'), str(root / 'main.cpp'), '-o', str(exe)]
        if os.environ.get('R03_SANITIZERS') == '1':
            cmd[1:1] = ['-fsanitize=address,undefined', '-fno-omit-frame-pointer']
        subprocess.run(cmd, check=True)
        for mode, expected in [('positive',0), ('watchdog',71), ('logger',71), ('invalid',0), ('existing',0)]:
            out = root / (mode + '.json')
            if mode == 'existing': out.write_text('unchanged')
            run = subprocess.run([str(exe),str(out),mode],capture_output=True,text=True,timeout=15)
            assert run.returncode == expected,(mode,run.returncode,run.stderr)
            if mode in ('positive','watchdog','logger'):
                raw=json.loads(out.read_text())
                assert raw['processId'] > 0 and raw['completedReports']==1
                normal = mode == 'positive'
                assert raw['runtimeAcceptance'] is False and raw['result'] == 'ObservedNotAccepted'
                assert raw['normalExitHookObserved'] is normal and raw['timedOut'] is not normal
                assert raw['witnessExitMode'] == ('NativeAtexit' if normal else 'WatchdogForcedExit')
                assert raw['ownerQuitNativeCalls'] == 1 and raw['ownerQuitReturned'] is True
                assert raw['finalState'] == 9 and raw['recovery']['terminalFailureCode'] == 13
                assert raw['requestSha256'] == 'b'*64 and raw['runId'] == 'a'*32
                assert raw['finalManagedLoggerCalls'] == (2 if mode=='logger' else 1)
            elif mode == 'existing': assert out.read_text()=='unchanged'
            else: assert not out.exists()
    print(json.dumps({'result':'Passed','cases':5,'actualNativeObserver':True,
        'vmCompletionAndState':'Mocked','unityRun':False,
        'sanitizers':os.environ.get('R03_SANITIZERS')=='1'}))

if __name__=='__main__': main()

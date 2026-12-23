#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <typeinfo>

#include <cppgc/allocation.h>
#include <cppgc/garbage-collected.h>
#include <cppgc/member.h>
#include <cppgc/visitor.h>
#include <libplatform/libplatform.h>
#include <v8-cppgc.h>
#include <v8-inspector.h>
#include <v8.h>

namespace {

class ExternalAscii final : public v8::String::ExternalOneByteStringResource {
 public:
  const char* data() const override { return "ok"; }
  size_t length() const override { return 2; }
};

class CustomAllocator final : public v8::ArrayBuffer::Allocator {
 public:
  void* Allocate(size_t length) override { return std::calloc(1, length); }
  void* AllocateUninitialized(size_t length) override { return std::malloc(length); }
  void Free(void* data, size_t) override { std::free(data); }
};

class InspectorClient final : public v8_inspector::V8InspectorClient {};

class TestNode final : public cppgc::GarbageCollected<TestNode> {
 public:
  void SetNext(TestNode* next) { next_ = next; }
  void Trace(cppgc::Visitor* visitor) const { visitor->Trace(next_); }

 private:
  cppgc::Member<TestNode> next_;
};

}

int main() {
  auto platform = v8::platform::NewDefaultPlatform();
  v8::V8::InitializePlatform(platform.get());
  cppgc::InitializeProcess(platform->GetPageAllocator());
  v8::V8::Initialize();

  CustomAllocator allocator;
  auto cpp_heap = v8::CppHeap::Create(platform.get(), v8::CppHeapCreateParams{{}});
  v8::CppHeap* heap = cpp_heap.get();

  v8::Isolate::CreateParams params;
  params.array_buffer_allocator = &allocator;
  params.cpp_heap = cpp_heap.release();
  v8::Isolate* isolate = v8::Isolate::New(params);

  bool passed = false;
  {
    v8::Isolate::Scope isolate_scope(isolate);
    v8::HandleScope handle_scope(isolate);

    InspectorClient inspector_client;
    auto inspector = v8_inspector::V8Inspector::create(isolate, &inspector_client);

    auto* first = cppgc::MakeGarbageCollected<TestNode>(heap->GetAllocationHandle());
    auto* second = cppgc::MakeGarbageCollected<TestNode>(heap->GetAllocationHandle());
    first->SetNext(second);

    v8::Local<v8::Context> context = v8::Context::New(isolate);
    v8::Context::Scope context_scope(context);

    // V8側が破棄時にdeleteするためヒープ確保が必須
    auto ext = v8::String::NewExternalOneByte(isolate, new ExternalAscii()).ToLocalChecked();
    (void)context->Global()->Set(context, v8::String::NewFromUtf8Literal(isolate, "ext"), ext);

    v8::Local<v8::String> source = v8::String::NewFromUtf8Literal(
        isolate,
        "ext === 'ok' && "
        "new Uint8Array([19, 23])[1] === 23 && "
        "new Intl.NumberFormat('en-US').format(1234) === '1,234' && "
        "new Intl.PluralRules('en-US').select(1) === 'one' && "
        "typeof WebAssembly === 'object'");
    v8::Local<v8::Script> script = v8::Script::Compile(context, source).ToLocalChecked();
    v8::Local<v8::Value> result = script->Run(context).ToLocalChecked();
    passed = result->IsTrue() && inspector != nullptr && std::strlen(typeid(allocator).name()) > 0;
  }

  isolate->Dispose();
  cppgc::ShutdownProcess();
  v8::V8::Dispose();
  v8::V8::DisposePlatform();

  if (!passed) {
    return 1;
  }
  std::puts("OK");
  return 0;
}

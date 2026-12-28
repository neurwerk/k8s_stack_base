// Build inside the pinned upstream module. Only Kubernetes object storage is
// mocked: the syncer and delta xDS discovery server are the controller's own.
package nativechat_test

import (
	"encoding/json"
	"net"
	"os"
	"testing"

	"github.com/agentgateway/agentgateway/api"
	"github.com/agentgateway/agentgateway/controller/pkg/agentgateway/testutils"
	"github.com/agentgateway/agentgateway/controller/pkg/syncer/krtxds"
	discovery "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	"google.golang.org/grpc"
	"istio.io/istio/pkg/kube"
)

func TestTranslate(t *testing.T) {
	input, err := os.ReadFile(os.Getenv("FIXTURE_MANIFESTS"))
	if err != nil {
		t.Fatal(err)
	}
	ctx := testutils.BuildMockPolicyContext(t, []any{string(input)})
	status, syncer := testutils.Syncer(t, ctx)
	var names []string
	var nativeRootRewrite bool
	for _, resource := range syncer.Outputs.Resources.List() {
		if resource.Gateway.String() != "infra-agentgateway/copilot-forward-proxy" {
			continue
		}
		names = append(names, resource.XDSResourceName())
		route := resource.Resource.GetRoute()
		if route.GetName().GetName() == "ai-copilot-chat-copilot" {
			for _, policy := range route.GetTrafficPolicies() {
				if prefix, ok := policy.GetUrlRewrite().GetPath().(*api.UrlRewrite_Prefix); ok && prefix.Prefix == "" {
					nativeRootRewrite = true
				}
			}
		}
	}
	// No compiled certificate material or fixture credentials in the summary.
	summary, err := json.Marshal(map[string]any{"resources": names, "nativeRootRewrite": nativeRootRewrite, "status": status.Dump()})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(os.Getenv("FIXTURE_OUTPUT"), summary, 0600); err != nil {
		t.Fatal(err)
	}
	if ready := os.Getenv("FIXTURE_XDS_LISTENER"); ready != "" {
		listener, err := net.Listen("tcp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		ds := krtxds.NewDiscoveryServer(nil, syncer.NackPublisher, syncer.Registrations...)
		ds.Start(ctx.Collections.KrtOpts.Stop)
		kube.WaitForCacheSync("nativechat", ctx.Collections.KrtOpts.Stop, ds.IsServerReady)
		ds.EnsureSynced()
		service := grpc.NewServer()
		discovery.RegisterAggregatedDiscoveryServiceServer(service, ds)
		if err := os.WriteFile(ready, []byte(listener.Addr().String()), 0600); err != nil {
			t.Fatal(err)
		}
		t.Fatal(service.Serve(listener))
	}
}

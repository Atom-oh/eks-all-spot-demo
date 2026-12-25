package main

import (
	"context"
	"encoding/json"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

// notices turns EC2 events into an annotation on the node, the same one as in part 1. The message is deleted only after the
// annotation is there, so a controller that dies in between gets it again.
type notices struct {
	client.Client
	sqs *sqs.Client
	url string
}

type ec2Event struct {
	Type   string    `json:"detail-type"`
	Time   time.Time `json:"time"`
	Detail struct {
		ID string `json:"instance-id"`
	} `json:"detail"`
}

func (n *notices) Start(ctx context.Context) error {
	for ctx.Err() == nil {
		o, err := n.sqs.ReceiveMessage(ctx, &sqs.ReceiveMessageInput{QueueUrl: &n.url, MaxNumberOfMessages: 10, WaitTimeSeconds: 10, VisibilityTimeout: 5})
		if err != nil {
			log.FromContext(ctx).Error(err, "queue")
			time.Sleep(time.Second)
			continue
		}
		for _, m := range o.Messages {
			var e ec2Event
			if json.Unmarshal([]byte(aws.ToString(m.Body)), &e) == nil && e.Detail.ID != "" && time.Since(e.Time) < 5*time.Minute {
				if err := n.mark(ctx, e); err != nil { // the message comes back in five seconds
					log.FromContext(ctx).Error(err, "mark", "instance", e.Detail.ID)
					continue
				}
			}
			_, _ = n.sqs.DeleteMessage(ctx, &sqs.DeleteMessageInput{QueueUrl: &n.url, ReceiptHandle: m.ReceiptHandle})
		}
	}
	return nil
}

// mark cordons the node of an instance and notes the time. Instances of other clusters have no node here and are ignored.
func (n *notices) mark(ctx context.Context, e ec2Event) error {
	var nodes corev1.NodeList
	if err := n.List(ctx, &nodes, client.HasLabels{poolLabel}); err != nil {
		return err
	}
	for i := range nodes.Items {
		x := &nodes.Items[i]
		if !strings.HasSuffix(x.Spec.ProviderID, "/"+e.Detail.ID) {
			continue
		}
		v := e.Time.UTC().Format(time.RFC3339)
		if e.Type != "EC2 Spot Instance Interruption Warning" {
			v = gone
			if x.DeletionTimestamp != nil {
				return nil // Karpenter ended it on purpose and is already cleaning up
			}
		}
		if old := x.Annotations[noticeAt]; old == gone || old != "" && v != gone {
			return nil
		}
		b, _ := json.Marshal(map[string]any{"metadata": map[string]any{"annotations": map[string]any{noticeAt: v}}, "spec": map[string]any{"unschedulable": true}})
		log.FromContext(ctx).Info("noticed", "node", x.Name, "notice", v)
		return client.IgnoreNotFound(n.Patch(ctx, x, client.RawPatch(types.MergePatchType, b)))
	}
	return nil
}

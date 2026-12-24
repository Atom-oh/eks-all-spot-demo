import unittest
from account import throttled
def e(role, err, name="AssignPrivateIpAddresses"): return {"eventTime": "t", "eventName": name, "errorCode": err, "userIdentity": {"sessionContext": {"sessionIssuer": {"userName": role}}}}
class Throttled(unittest.TestCase):
    def test_only_throttled_calls_of_others_are_reported(self):
        ours, others = throttled([e("lab-node", "Client.RequestLimitExceeded"), e("other-node", "Client.RequestLimitExceeded"), e("other-node", None), e("other-node", "Client.InsufficientCidrBlocks"), e("labour", "ThrottlingException")], "lab")
        self.assertEqual(ours, 1); self.assertEqual([x[1] for x in others], ["labour", "other-node"])
    def test_a_caller_without_a_role_is_not_ours(self):
        self.assertEqual(throttled([{"errorCode": "Client.RequestLimitExceeded", "userIdentity": {"type": "AWSService"}}], "lab")[1][0][1], "AWSService")
if __name__ == "__main__": unittest.main()
